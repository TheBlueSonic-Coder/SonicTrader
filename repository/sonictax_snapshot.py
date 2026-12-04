"""Read broker evidence from SonicTax and the SonicTrade standalone store."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from time import sleep
from xml.etree import ElementTree as ET


DATA_DIRECTORY = Path(__file__).resolve().parents[1] / "data"
SNAPSHOT_PATH = DATA_DIRECTORY / "sonictax.sqlite"
USER_DATABASE_PATH = DATA_DIRECTORY / "sonictrade.sqlite"
BROKER_DATABASE_PATH = DATA_DIRECTORY / "broker.sqlite"
BROKER_APPLICATION_ID = 0x534F4E42
BROKER_SCHEMA_VERSION = 3
SONICTAX_SCHEMA_VERSIONS = (3, 4, 5)

REQUIRED_COLUMNS = {
    "accounts": {"id", "broker", "broker_account_id"},
    "broker_transactions": {"id", "account_id", "kind", "identity_namespace", "broker_id", "leg_key"},
    "source_versions": {"id", "transaction_id", "attributes_json", "action_id"},
    "statement_occurrences": {"id", "file_id", "source_locator", "transaction_id", "version_id"},
    "imported_files": {"id", "original_name", "sha256"},
}


class SnapshotError(ValueError):
    """The source is unavailable or cannot safely provide broker evidence."""


class ConnectedDatabaseBusy(SnapshotError):
    """SQLite could not obtain a read view during the busy timeout."""


@dataclass(frozen=True)
class Occurrence:
    occurrence_id: int
    file_id: int
    file_name: str
    file_sha256: str
    locator: str


@dataclass(frozen=True)
class SourceVersion:
    version_id: int
    action_id: str
    attributes: dict
    occurrences: tuple[Occurrence, ...]


@dataclass(frozen=True)
class BrokerTransaction:
    transaction_id: int
    account_id: int
    broker: str
    account: str
    kind: str
    namespace: str
    broker_id: str
    leg_key: str
    versions: tuple[SourceVersion, ...]


@dataclass(frozen=True)
class StatementRef:
    file_id: int
    file_name: str
    file_sha256: str
    locator: str


@dataclass(frozen=True)
class Transfer:
    attributes: dict[str, str]
    source: StatementRef


@dataclass(frozen=True)
class FundsPosting:
    attributes: dict[str, str]
    source: StatementRef


@dataclass(frozen=True)
class OpenPosition:
    attributes: dict[str, str]
    source: StatementRef


@dataclass(frozen=True)
class Statement:
    account_id: int
    start: str
    end: str
    opened: str
    has_transfers: bool
    source: StatementRef
    transfers: tuple[Transfer, ...]
    funds: tuple[FundsPosting, ...] = ()
    base_currency: str = ""
    broker_account: str = ""
    closed: str = ""
    open_positions: tuple[OpenPosition, ...] = ()


class _FlexTree(ET.TreeBuilder):
    def doctype(self, name, public_id, system_id):
        raise ValueError("XML document type declarations are unsupported")

    def pi(self, target, text):
        raise ValueError("XML processing instructions are unsupported")


def _check_snapshot_sidecars(path: Path) -> None:
    if any(path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise SnapshotError(f"SonicTax snapshot has SQLite sidecar files. Supply a standalone snapshot at {path}")


def _connect_read_only(path: Path) -> sqlite3.Connection:
    # The supplied file must be a complete, static copy. Immutable mode avoids
    # SQLite creating or consulting journal sidecars during reads.
    if not path.is_file():
        raise SnapshotError(f"SonicTax snapshot missing. Expected file at {path}")
    _check_snapshot_sidecars(path)
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)


def _validate_schema(db: sqlite3.Connection) -> None:
    (version,) = db.execute("PRAGMA user_version").fetchone()
    (application_id,) = db.execute("PRAGMA application_id").fetchone()
    if application_id == BROKER_APPLICATION_ID:
        if version != BROKER_SCHEMA_VERSION:
            raise SnapshotError(f"Incompatible standalone broker schema version {version}. "
                                f"Expected version {BROKER_SCHEMA_VERSION}.")
    elif version not in SONICTAX_SCHEMA_VERSIONS:
        expected = ", ".join(map(str, SONICTAX_SCHEMA_VERSIONS))
        raise SnapshotError(f"Incompatible broker evidence schema version {version}. Expected one of {expected}.")
    tables = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
    for table, required in REQUIRED_COLUMNS.items():
        if table not in tables:
            raise SnapshotError(f"Incompatible broker evidence. Missing table {table}.")
        columns = {name for (name,) in db.execute("SELECT name FROM pragma_table_info(?)", (table,))}
        if missing := required - columns:
            raise SnapshotError(f"Incompatible broker evidence. Missing {table} columns {', '.join(sorted(missing))}.")


def _read_occurrences(db: sqlite3.Connection) -> dict[tuple[int, int], list[Occurrence]]:
    occurrences: dict[tuple[int, int], list[Occurrence]] = {}
    for occurrence_id, transaction_id, version_id, file_id, name, digest, locator in db.execute("""
        SELECT o.id, o.transaction_id, o.version_id, o.file_id, f.original_name, f.sha256, o.source_locator
        FROM statement_occurrences o
        LEFT JOIN imported_files f ON f.id = o.file_id
        ORDER BY f.sha256, o.source_locator
    """):
        if name is None or not digest or not locator:
            raise SnapshotError(f"Incomplete provenance for broker evidence occurrence {occurrence_id}.")
        occurrences.setdefault((transaction_id, version_id), []).append(
            Occurrence(occurrence_id, file_id, name, digest, locator)
        )
    return occurrences


def _read_transactions(db: sqlite3.Connection) -> tuple[BrokerTransaction, ...]:
    occurrences = _read_occurrences(db)
    versions: dict[int, list[SourceVersion]] = {}
    for version_id, transaction_id, raw, action_id in db.execute("""
        SELECT id, transaction_id, attributes_json, action_id FROM source_versions ORDER BY id
    """):
        try:
            attributes = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise SnapshotError(f"Invalid broker attributes in source version {version_id}.") from exc
        if not isinstance(attributes, dict):
            raise SnapshotError(f"Invalid broker attributes in source version {version_id}.")
        evidence = occurrences.pop((transaction_id, version_id), ())
        if not evidence:
            raise SnapshotError(f"Broker source version {version_id} has no statement occurrence.")
        versions.setdefault(transaction_id, []).append(SourceVersion(version_id, action_id, attributes, tuple(evidence)))
    if occurrences:
        raise SnapshotError("A broker statement occurrence has no matching source version.")

    transactions = []
    for transaction_id, account_id, broker, account, kind, namespace, broker_id, leg_key in db.execute("""
        SELECT t.id, t.account_id, a.broker, a.broker_account_id, t.kind, t.identity_namespace, t.broker_id, t.leg_key
        FROM broker_transactions t
        LEFT JOIN accounts a ON a.id = t.account_id
        ORDER BY t.id
    """):
        if broker is None or account is None:
            raise SnapshotError(f"Broker transaction {transaction_id} has no account.")
        candidates = versions.pop(transaction_id, ())
        if not candidates:
            raise SnapshotError(f"Broker transaction {transaction_id} has no source version.")
        transactions.append(BrokerTransaction(
            transaction_id, account_id, broker, account, kind, namespace, broker_id, leg_key, tuple(candidates)
        ))
    if versions:
        raise SnapshotError("A broker source version has no matching transaction.")
    return tuple(transactions)


def read_transactions(path: Path = SNAPSHOT_PATH) -> tuple[BrokerTransaction, ...]:
    path = path.resolve()
    try:
        with closing(_connect_read_only(path)) as db:
            _validate_schema(db)
            return _read_transactions(db)
    except sqlite3.Error as exc:
        raise SnapshotError(f"Could not read SonicTax snapshot at {path}. {exc}") from exc


_FLEX_SECTIONS = {
    "Trades": ("Trade", "EXECUTION", "trade"),
    "CashTransactions": ("CashTransaction", "DETAIL", "cash"),
    "CorporateActions": ("CorporateAction", "DETAIL", "corporate_action"),
}


def _count_matches(element) -> bool:
    count = element.get("count")
    return count is None or (count.isascii() and count.isdecimal() and int(count) == len(element))


def _read_statement_records(sections, locator, account, stored):
    for section_name, (tag, level, kind) in _FLEX_SECTIONS.items():
        section = sections.get(section_name)
        if section is None or not _count_matches(section):
            raise ValueError(f"Incomplete {section_name} section at {locator}")
        for index, row in enumerate(section, 1):
            if kind == "trade" and row.tag in ("Trade", "Order") and row.get("levelOfDetail") == "ORDER":
                continue
            address = f"{locator}/{section_name}/{row.tag}[{index}]"
            identifier = row.get("transactionID")
            if (row.tag != tag or row.get("levelOfDetail") != level or len(row)
                    or not identifier or row.get("accountId") != account):
                raise ValueError(f"Unsupported or incomplete broker row at {address}")
            expected = (
                "IBKR", account, kind, "transactionID", identifier,
                identifier if kind == "corporate_action" else "",
                row.get("actionID", "") if kind == "corporate_action" else "", row.attrib,
            )
            if stored.pop(address, None) != expected:
                raise ValueError(f"Stored broker occurrence differs from the XML at {address}")


def _read_flex_file(file_id, name, digest, xml, accounts, stored) -> tuple[Statement, ...]:
    if not isinstance(xml, bytes) or sha256(xml).hexdigest() != digest:
        raise ValueError("Original XML does not match its SHA-256")
    root = ET.fromstring(xml, parser=ET.XMLParser(target=_FlexTree()))
    if root.tag != "FlexQueryResponse" or root.get("type") != "AF" or len(root) != 1:
        raise ValueError("Expected an Activity Flex XML document")
    container = root[0]
    if container.tag != "FlexStatements" or not len(container) or "count" not in container.attrib or not _count_matches(container):
        raise ValueError("Invalid FlexStatements container")

    statements = []
    for index, statement in enumerate(container, 1):
        locator = f"/FlexQueryResponse/FlexStatements/FlexStatement[{index}]"
        account = statement.get("accountId")
        if statement.tag != "FlexStatement" or not account or account not in accounts:
            raise ValueError(f"Unknown statement account at {locator}")
        sections = {section.tag: section for section in statement}
        if len(sections) != len(statement):
            raise ValueError(f"Duplicate statement section at {locator}")
        unknown = sections.keys() - (_FLEX_SECTIONS.keys() | {"AccountInformation", "StmtFunds", "ConversionRates", "Transfers", "OpenPositions"})
        if unknown:
            raise ValueError(f"Unsupported statement sections at {locator}: {', '.join(sorted(unknown))}")
        _read_statement_records(sections, locator, account, stored)
        info = sections.get("AccountInformation")
        if info is not None and info.get("accountId") != account:
            raise ValueError(f"AccountInformation identifies a different account at {locator}")
        transfers = sections.get("Transfers")
        transfer_rows = []
        if transfers is not None:
            if not _count_matches(transfers):
                raise ValueError(f"Incomplete Transfers section at {locator}")
            for number, row in enumerate(transfers, 1):
                address = f"{locator}/Transfers/Transfer[{number}]"
                if (row.tag != "Transfer" or len(row) or row.get("levelOfDetail") != "TRANSFER"
                        or row.get("accountId") != account or not row.get("transactionID")):
                    raise ValueError(f"Unsupported securities transfer row at {address}")
                transfer_rows.append(Transfer(row.attrib, StatementRef(file_id, name, digest, address)))
        funds = sections.get("StmtFunds")
        fund_rows = []
        if funds is not None:
            if not _count_matches(funds):
                raise ValueError(f"Incomplete Statement of Funds section at {locator}")
            for number, row in enumerate(funds, 1):
                address = f"{locator}/StmtFunds/StatementOfFundsLine[{number}]"
                if row.tag != "StatementOfFundsLine" or len(row) or row.get("accountId", account) != account:
                    raise ValueError(f"Unsupported funds row at {address}")
                fund_rows.append(FundsPosting(row.attrib, StatementRef(file_id, name, digest, address)))
        positions = sections.get("OpenPositions")
        position_rows = ()
        if positions is not None and _count_matches(positions) and all(
            row.tag == "OpenPosition" and not len(row) and row.get("accountId", account) == account
            for row in positions
        ):
            position_rows = tuple(
                OpenPosition(row.attrib, StatementRef(file_id, name, digest, f"{locator}/OpenPositions/OpenPosition[{index}]"))
                for index, row in enumerate(positions, 1)
            )
        statements.append(Statement(
            accounts[account], statement.get("fromDate", ""), statement.get("toDate", ""),
            info.get("dateOpened", "") if info is not None else "", transfers is not None,
            StatementRef(file_id, name, digest, locator), tuple(transfer_rows), tuple(fund_rows),
            info.get("currency", "") if info is not None else "", account,
            closed=info.get("dateClosed", "") if info is not None else "",
            open_positions=position_rows,
        ))
    if stored:
        raise ValueError("The database contains extra occurrences absent from the XML")
    return tuple(statements)


History = tuple[tuple[BrokerTransaction, ...], tuple[Statement, ...]]


def broker_key(transaction: BrokerTransaction) -> tuple[str, ...]:
    return (transaction.broker, transaction.account, transaction.kind, transaction.namespace,
            transaction.broker_id, transaction.leg_key)


def version_key(version: SourceVersion) -> tuple:
    return version.action_id, tuple(sorted(version.attributes.items()))


def reference_key(source: Occurrence | StatementRef) -> tuple[str, str]:
    return source.file_sha256, source.locator


def _read_history(db: sqlite3.Connection, *, file_id: int | None = None) -> History:
    _validate_schema(db)
    if not db.execute("SELECT 1 FROM pragma_table_info('imported_files') WHERE name = 'xml'").fetchone():
        raise SnapshotError("Incompatible broker evidence. Missing imported_files column xml.")
    transactions = _read_transactions(db)
    accounts = dict(db.execute("SELECT broker_account_id, id FROM accounts WHERE broker = 'IBKR'"))
    occurrences = {}
    for transaction in transactions:
        for version in transaction.versions:
            for source in version.occurrences:
                if file_id is not None and source.file_id != file_id:
                    continue
                rows = occurrences.setdefault(source.file_id, {})
                if source.locator in rows:
                    raise SnapshotError(f"Duplicate broker occurrence in source statement file {source.file_id}.")
                rows[source.locator] = (*broker_key(transaction), version.action_id, version.attributes)
    statements = []
    files = db.execute(
        "SELECT id, original_name, sha256, xml FROM imported_files WHERE (? IS NULL OR id = ?) ORDER BY sha256",
        (file_id, file_id),
    )
    for source_id, name, digest, xml in files:
        try:
            statements.extend(_read_flex_file(source_id, name, digest, xml, accounts, occurrences.pop(source_id, {})))
        except (ValueError, ET.ParseError, LookupError) as exc:
            raise SnapshotError(f"Cannot verify source statement file {source_id}. {exc}") from exc
    if occurrences:
        raise SnapshotError("Some source occurrences refer to missing statement files.")
    ordered = tuple(
        replace(row, versions=tuple(sorted(row.versions, key=version_key))) if len(row.versions) > 1 else row
        for row in sorted(transactions, key=broker_key)
    )
    return ordered, tuple(statements)


def _has_foreign_key_violations(db: sqlite3.Connection) -> bool:
    supporting_keys = db.execute('''
        SELECT id, seq, "table", "from", "to"
        FROM pragma_foreign_key_list('flex_supporting_rows', 'main')
        ORDER BY id, seq
    ''').fetchall()
    if supporting_keys != [(0, 0, 'flex_statements', 'file_id', 'file_id'),
                           (0, 1, 'flex_statements', 'statement_index', 'statement_index')]:
        return db.execute('PRAGMA main.foreign_key_check').fetchone() is not None
    statement_keys = db.execute('''
        SELECT name, type FROM pragma_table_info('flex_statements', 'main')
        WHERE pk > 0 ORDER BY pk
    ''').fetchall()
    if statement_keys != [('file_id', 'INTEGER'), ('statement_index', 'INTEGER')]:
        return db.execute('PRAGMA main.foreign_key_check').fetchone() is not None

    # Let SQLite validate the key definition itself. For the data check, seek
    # the large schema 4 statement rows once per distinct reference, using
    # the parent columns' affinity and collation as SQLite does.
    db.execute('EXPLAIN PRAGMA main.foreign_key_check(flex_supporting_rows)').fetchone()
    if db.execute('''
        SELECT 1 FROM (
            SELECT DISTINCT file_id COLLATE BINARY AS file_id,
                            statement_index COLLATE BINARY AS statement_index
            FROM main.flex_supporting_rows
            WHERE file_id IS NOT NULL AND statement_index IS NOT NULL
        ) AS supporting
        WHERE NOT EXISTS (
            SELECT 1 FROM main.flex_statements AS statement
            WHERE statement.file_id = +supporting.file_id
              AND statement.statement_index = +supporting.statement_index
        ) LIMIT 1
    ''').fetchone():
        return True
    tables = db.execute("SELECT name FROM main.sqlite_schema WHERE type = 'table' AND name <> 'flex_supporting_rows'")
    return any(db.execute("SELECT 1 FROM pragma_foreign_key_check(?, 'main') LIMIT 1", (table,)).fetchone()
               for (table,) in tables)


def _read_live_history(path: Path, *, standalone: bool, verify_integrity: bool = False) -> History:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5.0 if standalone else 2.0)) as db:
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        is_broker = db.execute("PRAGMA application_id").fetchone()[0] == BROKER_APPLICATION_ID
        if standalone and not is_broker:
            raise SnapshotError("The file is not a SonicTrade standalone broker database.")
        if not standalone and is_broker:
            raise SnapshotError("Choose an existing SonicTax database. This file is a SonicTrade standalone broker database.")
        if verify_integrity:
            _validate_schema(db)
            if db.execute("PRAGMA integrity_check").fetchall() != [('ok',)]:
                raise SnapshotError("The SonicTax database failed SQLite's integrity check.")
            if _has_foreign_key_violations(db):
                raise SnapshotError("The SonicTax database contains invalid record relationships.")
        return _read_history(db)


def read_connected_history(path: Path, *, verify_integrity: bool = False) -> History:
    """Read one committed view of an existing SonicTax database."""
    try:
        return _read_live_history(path.resolve(), standalone=False, verify_integrity=verify_integrity)
    except sqlite3.Error as exc:
        if (getattr(exc, 'sqlite_errorcode', 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise ConnectedDatabaseBusy('The SonicTax database is busy. Wait for the import to finish, then retry.') from exc
        raise SnapshotError(f"Could not read the connected SonicTax database. {exc}") from exc
    except OSError as exc:
        raise SnapshotError(f"Could not access the connected SonicTax database. {exc}") from exc


def read_history(path: Path = SNAPSHOT_PATH, *, standalone: bool = False) -> History:
    """Verify the original evidence and occurrences in one database read."""
    source = "standalone broker database" if standalone else "SonicTax snapshot"
    try:
        path = path.resolve()
        if standalone:
            return _read_live_history(path, standalone=True)
        with closing(_connect_read_only(path)) as db:
            if db.execute("PRAGMA application_id").fetchone()[0] == BROKER_APPLICATION_ID:
                raise SnapshotError("Select a SonicTax snapshot. The file is a SonicTrade standalone broker database.")
            return _read_history(db)
    except (OSError, sqlite3.Error) as exc:
        raise SnapshotError(f"Could not read {source} at {path}. {exc}") from exc


@contextmanager
def stage_snapshot(target: Path, content: bytes):
    """Stage and verify a backup with every file and database handle closed."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, prefix='.snapshot-', suffix='.sqlite', delete=False) as file:
        staged = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            with closing(_connect_read_only(staged)) as db:
                if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                    raise SnapshotError('The uploaded SQLite backup failed its integrity check.')
            read_history(staged)
            yield staged
        finally:
            file.close()
            staged.unlink(missing_ok=True)


def install_snapshot(staged: Path, target: Path) -> None:
    for delay in (0.05, 0.1, 0.2, None):
        _check_snapshot_sidecars(target)
        try:
            os.replace(staged, target)
            return
        except OSError as exc:
            if delay is None or getattr(exc, 'winerror', None) not in (5, 32, 33):
                raise SnapshotError(
                    'Could not replace the installed snapshot. Close other programs using the file, '
                    'check that the data folder is writable, and try again.'
                ) from exc
            sleep(delay)
