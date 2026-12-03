"""Persist SonicTrade's explicit transfer ownership decisions."""

from contextlib import closing
from dataclasses import dataclass
from datetime import date
from pathlib import Path
import sqlite3

from repository.sonictax_snapshot import USER_DATABASE_PATH
from repository.user_store import validate_user_store, write_user_store


class OwnershipError(ValueError):
    """A transfer ownership decision cannot be read or saved."""


@dataclass(frozen=True, order=True)
class AccountPair:
    broker: str
    first: str
    second: str

    @classmethod
    def between(cls, broker: str, left: str, right: str) -> "AccountPair":
        return cls(broker, *sorted((left, right)))


@dataclass(frozen=True)
class Ownership:
    pair: AccountPair
    start: date
    end: date

    def covers(self, day: date) -> bool:
        return self.start <= day <= self.end


def load_ownership(path: Path = USER_DATABASE_PATH) -> dict[AccountPair, Ownership]:
    path = path.resolve()
    if not path.exists():
        return {}
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            validate_user_store(db)
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='transfer_ownership' AND type='table'").fetchone():
                return {}
            result = {}
            for broker, first, second, start, end in db.execute(
                "SELECT broker, first_account, second_account, start_date, end_date FROM transfer_ownership"
            ):
                pair = AccountPair(broker, first, second)
                result[pair] = Ownership(pair, date.fromisoformat(start), date.fromisoformat(end))
            return result
    except (sqlite3.Error, ValueError) as exc:
        raise OwnershipError(f"Cannot read transfer ownership decisions. {exc}") from exc


def save_ownership(decision: Ownership, path: Path = USER_DATABASE_PATH) -> None:
    pair = decision.pair
    if not pair.broker or not pair.first or pair.first >= pair.second or decision.start > decision.end:
        raise OwnershipError("Choose two different accounts and a valid inclusive date range.")
    try:
        with write_user_store(path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS transfer_ownership (
                    broker TEXT NOT NULL, first_account TEXT NOT NULL, second_account TEXT NOT NULL,
                    start_date TEXT NOT NULL, end_date TEXT NOT NULL,
                    PRIMARY KEY (broker, first_account, second_account),
                    CHECK (first_account < second_account AND start_date <= end_date)
                )
            """)
            db.execute("""
                INSERT INTO transfer_ownership VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (broker, first_account, second_account)
                DO UPDATE SET start_date = excluded.start_date, end_date = excluded.end_date
            """, (pair.broker, pair.first, pair.second, decision.start.isoformat(), decision.end.isoformat()))
    except (sqlite3.Error, ValueError, OSError) as exc:
        raise OwnershipError(f"Cannot save transfer ownership. {exc}") from exc


def revoke_ownership(pair: AccountPair, path: Path = USER_DATABASE_PATH) -> None:
    try:
        if not path.exists():
            return
        with write_user_store(path) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='transfer_ownership' AND type='table'").fetchone():
                return
            db.execute(
                "DELETE FROM transfer_ownership WHERE broker=? AND first_account=? AND second_account=?",
                (pair.broker, pair.first, pair.second),
            )
    except (sqlite3.Error, ValueError, OSError) as exc:
        raise OwnershipError(f"Cannot revoke transfer ownership. {exc}") from exc
