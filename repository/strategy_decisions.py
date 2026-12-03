"""Persist investor decisions about option opening quantities."""

from contextlib import closing
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from repository.user_store import validate_user_store, write_user_store


class StrategyDecisionError(ValueError):
    """A strategy decision could not be read or saved."""


@dataclass(frozen=True)
class OpeningClaim:
    broker_key: tuple[str, ...]
    version: str
    references: tuple[tuple[str, str], ...]
    start: int
    quantity: int

    @property
    def end(self) -> int:
        return self.start + self.quantity


@dataclass(frozen=True)
class StrategyDecision:
    id: str
    disposition: str
    claims: tuple[OpeningClaim, ...]


@dataclass(frozen=True)
class CoveredCallDecision:
    id: str
    disposition: str
    instrument: str
    closed: date


@dataclass(frozen=True)
class StrategyDecisions:
    revision: str
    decisions: tuple[StrategyDecision, ...]
    covered_calls: tuple[CoveredCallDecision, ...] = ()


def _read(db: sqlite3.Connection | None) -> StrategyDecisions:
    rows = ()
    covered = ()
    if db is not None and db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='strategy_decision'"
    ).fetchone():
        rows = tuple(db.execute("SELECT id, disposition, claims FROM strategy_decision ORDER BY id"))
    if db is not None and db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='covered_call_decision'"
    ).fetchone():
        covered = tuple(db.execute("SELECT id, disposition, instrument, closed FROM covered_call_decision ORDER BY id"))
    decisions = tuple(StrategyDecision(key, disposition, tuple(
        OpeningClaim(tuple(identity), version, tuple(map(tuple, references)), start, quantity)
        for identity, version, references, start, quantity in json.loads(payload)
    )) for key, disposition, payload in rows)
    revision = sha256(json.dumps((rows, covered), separators=(",", ":")).encode()).hexdigest()
    return StrategyDecisions(revision, decisions, tuple(
        CoveredCallDecision(key, disposition, instrument, date.fromisoformat(closed))
        for key, disposition, instrument, closed in covered
    ))


def load_strategy_decisions(path: Path) -> StrategyDecisions:
    if not path.exists():
        return _read(None)
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            validate_user_store(db)
            return _read(db)
    except (sqlite3.Error, ValueError, TypeError) as exc:
        raise StrategyDecisionError(f"Cannot read strategy decisions. {exc}") from exc


def save_strategy_decision(
    path: Path, expected: str, key: str, decision: StrategyDecision | CoveredCallDecision | None,
    *, covered_call: bool = False,
) -> None:
    try:
        with write_user_store(path) as db:
            current = _read(db)
            if current.revision != expected:
                raise StrategyDecisionError("Strategy decisions changed. Reload and review the decision again.")
            if covered_call:
                _save_covered_call(db, key, decision)
                return
            db.execute("""
                CREATE TABLE IF NOT EXISTS strategy_decision (
                    id TEXT PRIMARY KEY,
                    disposition TEXT NOT NULL CHECK (disposition IN ('confirmed', 'rejected')),
                    claims TEXT NOT NULL
                )
            """)
            if decision is None:
                db.execute("DELETE FROM strategy_decision WHERE id=?", (key,))
                return
            if decision.id != key or not decision.claims:
                raise StrategyDecisionError("Choose a strategy and its opening quantities.")
            if decision.disposition == "confirmed":
                claims = sorted(
                    (claim.broker_key, claim.version, claim.start, claim.end)
                    for item in (*current.decisions, decision)
                    if item.disposition == "confirmed" and (item is decision or item.id != key)
                    for claim in item.claims
                )
                if any(start < 0 or end <= start for _, _, start, end in claims) or any(
                    left[:2] == right[:2] and left[3] > right[2] for left, right in zip(claims, claims[1:])
                ):
                    raise StrategyDecisionError("The same opening quantity cannot belong to more than one grouping.")
            payload = json.dumps([
                (claim.broker_key, claim.version, claim.references, claim.start, claim.quantity)
                for claim in decision.claims
            ], separators=(",", ":"))
            db.execute("""
                INSERT INTO strategy_decision VALUES (?, ?, ?)
                ON CONFLICT (id) DO UPDATE SET disposition=excluded.disposition, claims=excluded.claims
            """, (key, decision.disposition, payload))
    except StrategyDecisionError:
        raise
    except (sqlite3.Error, ValueError, TypeError) as exc:
        raise StrategyDecisionError(f"Cannot save strategy decision. {exc}") from exc


def _save_covered_call(db: sqlite3.Connection, key: str, decision: CoveredCallDecision | None) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS covered_call_decision (
            id TEXT PRIMARY KEY,
            disposition TEXT NOT NULL CHECK (disposition IN ('confirmed', 'rejected')),
            instrument TEXT NOT NULL,
            closed TEXT NOT NULL
        )
    """)
    if decision is None:
        db.execute("DELETE FROM covered_call_decision WHERE id=?", (key,))
        return
    if not isinstance(decision, CoveredCallDecision) or decision.id != key:
        raise StrategyDecisionError("Choose a covered-call candidate.")
    db.execute("""
        INSERT INTO covered_call_decision VALUES (?, ?, ?, ?)
        ON CONFLICT (id) DO UPDATE SET disposition=excluded.disposition,
            instrument=excluded.instrument, closed=excluded.closed
    """, (key, decision.disposition, decision.instrument, decision.closed.isoformat()))
