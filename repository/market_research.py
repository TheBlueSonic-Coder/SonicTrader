"""Read the market-only extract of a standalone, externally managed research archive."""

from contextlib import closing
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from pathlib import Path
import re
import sqlite3
from types import MappingProxyType
from typing import Mapping

from repository.user_store import validate_user_store, write_user_store


COMPONENTS = ("qqq_safety_01", "vix_safety_01", "soxx_safety_01", "us10y_safety_01",
              "iwm_safety_01", "oil_safety_01")
ASSET = "calibration/market_history.csv"


@dataclass(frozen=True)
class Archive:
    path: Path
    fingerprint: str
    version: str
    sessions: Mapping
    previous: Mapping


def read_archive(path: Path) -> Archive:
    path = path.expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Choose a SQLite archive file.")
    def signature():
        if any(p.exists() and p.stat().st_size for p in (Path(str(path) + "-wal"), Path(str(path) + "-journal"))):
            raise ValueError("Select a standalone archive without pending SQLite changes.")
        st = path.stat()
        return st.st_ino, st.st_size, st.st_mtime_ns

    before = signature()
    with path.open("rb") as stream:
        digest = sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if not {"source_assets", "market_history"} <= tables:
            raise ValueError("Missing historical market reference tables.")
        assets = db.execute("SELECT source_path, sha256, row_count FROM source_assets WHERE table_name='market_history'").fetchall()
        if len(assets) != 1:
            raise ValueError("Missing or ambiguous market-history source identity.")
        origin, version, count = assets[0]
        if origin != ASSET or not re.fullmatch("[0-9a-fA-F]{64}", version or ""):
            raise ValueError("Invalid market-history source identity or version.")
        rows = db.execute("SELECT date, market_safety_band, market_safety_score, " + ", ".join(COMPONENTS)
                          + " FROM market_history ORDER BY date")
        sessions = {}
        for raw, *values in rows:
            try:
                day = date.fromisoformat(raw)
            except (TypeError, ValueError):
                raise ValueError("Invalid ISO session date.") from None
            if raw != day.isoformat() or day in sessions:
                raise ValueError("Session dates must be unique ISO dates.")
            sessions[day] = tuple(values)
    if not sessions or len(sessions) != count:
        raise ValueError("Market-history row count differs from the source manifest or is empty.")
    if signature() != before:
        raise ValueError("The research archive changed during inspection.")
    days = tuple(sessions)
    return Archive(path, digest.hexdigest(), version, MappingProxyType(sessions),
                   MappingProxyType(dict(zip(days[1:], days))))


def selected_archive(store: Path):
    if not store.exists():
        return None
    with closing(sqlite3.connect(store.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        validate_user_store(db)
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='historical_research'").fetchone():
            return None
        row = db.execute("SELECT path, fingerprint FROM historical_research WHERE id=1").fetchone()
        return (Path(row[0]), row[1]) if row else None


def save_archive(store: Path, archive: Archive | None):
    with write_user_store(store) as db:
        db.execute("CREATE TABLE IF NOT EXISTS historical_research "
                   "(id INTEGER PRIMARY KEY CHECK(id=1), path TEXT NOT NULL, fingerprint TEXT NOT NULL)")
        if archive is None:
            db.execute("DELETE FROM historical_research WHERE id=1")
        else:
            db.execute("INSERT OR REPLACE INTO historical_research VALUES (1,?,?)",
                       (str(archive.path), archive.fingerprint))
