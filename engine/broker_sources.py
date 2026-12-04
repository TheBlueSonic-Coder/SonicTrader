"""Select one history source and coordinate its evidence and settings changes."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from pathlib import Path
import sqlite3
from threading import Lock
from uuid import uuid4

from engine.broker_activity import broker_day
from engine.execution import event_day
from engine.statement_coverage import assess_coverage, verified_account_closures
from repository.broker_import import import_flex_bytes, initialize_empty_broker
from repository.sonictax_snapshot import (
    BROKER_DATABASE_PATH, SNAPSHOT_PATH, USER_DATABASE_PATH, ConnectedDatabaseBusy, History, SnapshotError,
    install_snapshot, read_connected_history, read_history, stage_snapshot,
)
from repository.transfer_ownership import AccountPair, Ownership, revoke_ownership, save_ownership
from repository.strategy_decisions import CoveredCallDecision, StrategyDecision, save_strategy_decision
from repository.user_store import SourceSettings, load_source_settings, protect_path, save_account_closure, save_source_settings


class SourceMode(StrEnum):
    SONICTAX = 'sonictax'
    SONICTAX_DIRECT = 'sonictax-direct'
    STANDALONE = 'standalone'

    @property
    def label(self) -> str:
        return {
            SourceMode.SONICTAX: 'SonicTax snapshot',
            SourceMode.SONICTAX_DIRECT: 'Direct SonicTax connection',
            SourceMode.STANDALONE: 'Standalone mode',
        }[self]


class SourceError(SnapshotError):
    """A broker source operation could not be completed."""


@dataclass(frozen=True)
class SourceView:
    mode: SourceMode | None
    revision: str
    history: History = ((), ())
    through: date | None = None
    error: str = ''
    direct_path: Path | None = None

    @property
    def empty(self) -> bool:
        return self.mode is SourceMode.STANDALONE and not any(self.history) and not self.error


def latest_verified_coverage(history: History, today: date) -> date | None:
    transactions, statements = history
    by_account = defaultdict(list)
    activity = defaultdict(set)
    for statement in statements:
        by_account[statement.account_id].append(statement)
        activity[statement.account_id].update(broker_day(row.attributes.get('date')) for row in statement.transfers)
    for transaction in transactions:
        activity[transaction.account_id].update(event_day(transaction.kind, version.attributes)
                                                for version in transaction.versions)
    ends = (assess_coverage(periods, activity[account], today, today).through
            for account, periods in by_account.items())
    return max((end for end in ends if end is not None), default=None)


def _absolute_path(value: str | Path) -> Path:
    path = Path(str(value).strip().strip('"'))
    if not path.is_absolute():
        raise SourceError('Enter the full path on this computer, including the drive or root directory.')
    return path.resolve()


def list_database_locations(location: str) -> tuple[Path, tuple[tuple[bool, Path], ...]]:
    """List folders and SQLite files on the local SonicTrade host."""
    path = _absolute_path(location) if location.strip() else Path.home()
    if not path.is_dir() and path.suffix.lower() in {'.sqlite', '.sqlite3', '.db'}:
        path = path.parent
    entries = []
    for item in path.iterdir():
        if item.is_dir():
            entries.append((False, item))
        elif item.suffix.lower() in {'.sqlite', '.sqlite3', '.db'} and item.is_file():
            entries.append((True, item))
    return path, tuple(sorted(entries, key=lambda entry: (entry[0], entry[1].name.casefold())))


class BrokerSources:
    def __init__(self, snapshot: Path = SNAPSHOT_PATH, broker: Path = BROKER_DATABASE_PATH,
                 user: Path = USER_DATABASE_PATH):
        self.snapshot = snapshot
        self.broker = broker
        self.user = user
        self._guard = Lock()
        self._initialized = False
        self._mode = None
        self._direct_path: Path | None = None
        self._connected_state = None
        self.revision = uuid4().hex

    def _initialize(self) -> History | None:
        if self._initialized:
            return None
        saved = load_source_settings(self.user)
        history = None
        if saved is not None:
            self._mode = SourceMode(saved.mode)
            self._direct_path = saved.direct_path
        elif self.snapshot.is_file():
            try:
                history = read_history(self.snapshot)
            except SnapshotError:
                pass  # Setup can accept a replacement or an explicit choice of standalone.
            else:
                self._save_mode(SourceMode.SONICTAX)
        self._initialized = True
        return history

    def _protect_destination(self, target: Path, *other: Path) -> None:
        if self._direct_path is not None:
            other = (*other, self._direct_path)
        protect_path(target, *other, target.parent / 'application.sqlite')

    def _save_mode(self, mode: SourceMode, direct_path: Path | None = None) -> None:
        direct_path = direct_path if direct_path is not None else self._direct_path
        self._protect_destination(self.user, self.snapshot, self.broker)
        save_source_settings(self.user, SourceSettings(mode.value, direct_path))
        self._mode = mode
        self._direct_path = direct_path
        self._connected_state = None
        self.revision = uuid4().hex

    def _read_connected(self, path: Path | None, *, verify_integrity: bool = False) -> History:
        if path is None or not path.is_absolute() or not path.is_file():
            raise SourceError('The SonicTax database could not be found. Browse for it or enter its new full path.')
        protect_path(path, self.snapshot, self.broker, self.user, self.user.parent / 'application.sqlite')
        return read_connected_history(path, verify_integrity=verify_integrity)

    def _observe_connected_state(self, history: History | None) -> None:
        if history is None:
            state = False
        else:
            transactions, statements = history
            state = (
                tuple((tx.transaction_id, tx.account_id, tuple(v.version_id for v in tx.versions)) for tx in transactions),
                tuple((stmt.account_id, stmt.source) for stmt in statements),
            )
        if self._connected_state is not None and state != self._connected_state:
            self.revision = uuid4().hex
        self._connected_state = state

    def _current_connected_history(self) -> History:
        try:
            history = self._read_connected(self._direct_path)
        except ConnectedDatabaseBusy:
            raise
        except (OSError, ValueError):
            self._observe_connected_state(None)
            raise
        self._observe_connected_state(history)
        return history

    def view(self) -> SourceView:
        with self._guard:
            try:
                history = self._initialize()
                if self._mode is SourceMode.SONICTAX and history is None:
                    history = read_history(self.snapshot)
                if self._mode is SourceMode.STANDALONE:
                    history = read_history(self.broker, standalone=True)
                if self._mode is SourceMode.SONICTAX_DIRECT:
                    history = self._current_connected_history()
            except (sqlite3.Error, OSError, ValueError) as exc:
                return SourceView(self._mode, self.revision, error=str(exc), direct_path=self._direct_path)
            revision, mode, direct_path = self.revision, self._mode, self._direct_path
        history = history or ((), ())
        return SourceView(mode, revision, history, latest_verified_coverage(history, date.today()), direct_path=direct_path)

    def _require_revision(self, expected: str) -> None:
        self._initialize()
        if self.revision != expected:
            raise SourceError('The broker data source changed. Reload this page and try again.')

    def select(self, mode: SourceMode, expected: str, direct_path: str | Path | None = None) -> None:
        mode = SourceMode(mode)
        with self._guard:
            self._require_revision(expected)
            if mode is SourceMode.SONICTAX_DIRECT:
                path = _absolute_path(direct_path) if direct_path is not None else self._direct_path
                history = self._read_connected(path, verify_integrity=True)
                if mode is not self._mode or path != self._direct_path:
                    self._save_mode(mode, path)
                self._observe_connected_state(history)
                return
            if mode is self._mode:
                return
            if mode is SourceMode.SONICTAX:
                read_history(self.snapshot)
            elif not self.broker.exists():
                self._protect_destination(self.broker, self.snapshot, self.user)
                initialize_empty_broker(self.broker)
            self._save_mode(mode)

    def refresh(self, content: bytes, expected: str) -> str:
        with stage_snapshot(self.snapshot, content) as staged:
            with self._guard:
                self._require_revision(expected)
                self._protect_destination(self.snapshot, self.broker, self.user)
                install_snapshot(staged, self.snapshot)
                self.revision = uuid4().hex
                return self.revision

    def snapshot_status(self) -> str:
        with self._guard:
            try:
                read_history(self.snapshot)
            except SnapshotError as exc:
                return str(exc)
            return ''

    def import_file(self, name: str, content: bytes, expected: str) -> tuple[dict, str]:
        with self._guard:
            self._require_revision(expected)
            if self._mode is not SourceMode.STANDALONE:
                raise SourceError('Choose standalone mode in Settings to import Flex statements.')
            self._protect_destination(self.broker, self.snapshot, self.user)
            result = import_flex_bytes(self.broker, content, name)
            if not result['duplicate_file']:
                self.revision = uuid4().hex
            return result, self.revision

    def change_ownership(self, decision: Ownership | AccountPair, expected: str) -> str:
        with self._guard:
            self._require_revision(expected)
            if self._mode is SourceMode.SONICTAX_DIRECT:
                self._current_connected_history()
                self._require_revision(expected)
            self._protect_destination(self.user, self.snapshot, self.broker)
            if isinstance(decision, Ownership):
                save_ownership(decision, self.user)
            else:
                revoke_ownership(decision, self.user)
            self.revision = uuid4().hex
            return self.revision

    def confirm_account_closure(self, view: SourceView, account: str, closed: date | None) -> None:
        with self._guard:
            self._require_revision(view.revision)
            history = self._current_connected_history() if self._mode is SourceMode.SONICTAX_DIRECT else view.history
            self._require_revision(view.revision)
            matching = {statement.account_id for statement in history[1] if statement.broker_account == account}
            if len(matching) != 1:
                raise SourceError('Choose an account from the active broker statements.')
            if closed is not None:
                if closed > date.today():
                    raise SourceError('Enter a closure date on or before today.')
                resolved = verified_account_closures(history, {account: closed})
                if resolved.get(next(iter(matching))) != closed:
                    raise SourceError('The closure date conflicts with the imported account dates or recorded activity.')
            self._protect_destination(self.user, self.snapshot, self.broker)
            save_account_closure(self.user, account, closed)
            self.revision = uuid4().hex

    def change_strategy_decision(
        self, expected: str, decision_revision: str, key: str,
        decision: StrategyDecision | CoveredCallDecision | None, *, covered_call: bool = False,
    ) -> None:
        with self._guard:
            self._require_revision(expected)
            if self._mode is SourceMode.SONICTAX_DIRECT:
                self._current_connected_history()
                self._require_revision(expected)
            self._protect_destination(self.user, self.snapshot, self.broker)
            save_strategy_decision(self.user, decision_revision, key, decision, covered_call=covered_call)


sources = BrokerSources()
