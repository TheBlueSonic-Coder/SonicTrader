"""Archived backfill beside independently verified broker observations."""

from dataclasses import dataclass
from datetime import date
from math import isfinite
from pathlib import Path
import sqlite3

from engine.execution import trade_moment
from repository.market_research import COMPONENTS, Archive, read_archive, save_archive, selected_archive


BANDS = ("GREEN", "YELLOW", "ORANGE", "RED", "Unavailable")
DIMENSION = "Market Safety band"
MIXED = "Mixed-band wheels"
UNKNOWN = "Unavailable wheel attribution"
RESEARCH_ERRORS = (ValueError, OSError, sqlite3.Error)


@dataclass(frozen=True)
class Research:
    archive: Archive | None = None
    status: str = "Historical market research disconnected"
    path: Path | None = None
    fingerprint: str = ""


def inspect_archive(location):
    archive = read_archive(Path(location))
    days = archive.sessions
    return Research(archive, f"Archived Market Safety · {len(days)} sessions · {min(days)} to {max(days)}"
                    f" · market_history.csv version {archive.version}", archive.path, archive.fingerprint)


def connect_archive(store, location, expected_fingerprint):
    result = inspect_archive(location)
    if result.fingerprint != expected_fingerprint:
        raise ValueError("Research archive replaced since inspection. Inspect the new version before connecting.")
    save_archive(store, result.archive)
    return result


def disconnect_archive(store):
    save_archive(store, None)
    return Research()


def load_research(store):
    path, fingerprint = None, ""
    try:
        selected = selected_archive(store)
        if selected is None:
            return Research()
        path, fingerprint = selected
        result = inspect_archive(path)
        if result.fingerprint != fingerprint:
            raise ValueError("Archive replaced. Inspect and accept its version in Settings.")
        return result
    except RESEARCH_ERRORS as exc:
        return Research(None, f"Historical market research unavailable · {exc}", path, fingerprint)


def research_revision(store):
    """Lightweight invalidation for an open Insights page, including disconnects in another tab."""
    try:
        selected = selected_archive(store)
        if selected is None:
            return None
        path, pinned = selected
        signatures = []
        for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-journal")):
            st = candidate.stat() if candidate.exists() else None
            signatures.append((st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns) if st else None)
        return path, pinned, tuple(signatures)
    except RESEARCH_ERRORS as exc:
        return str(exc)


@dataclass(frozen=True)
class OrderContext:
    opening: object
    timestamp: str | None
    trade_date: date
    reference_session: date | None
    band: str
    score: float | None
    components: tuple
    fingerprint: str
    reason: str
    archived_band: str | None = None


def classify(order, research):
    day = order.opened
    first_day = [entry.execution for entry in order.entries if entry.day == day]
    moments = [trade_moment(e.source.attributes) for e in first_day]
    missing = next((i for i, moment in enumerate(moments) if moment is None), None)
    index = missing if missing is not None else min(range(len(moments)), key=moments.__getitem__)
    first = first_day[index]
    reason, previous, band, score, components = "", None, "Unavailable", None, ()
    label = None
    archive = research.archive
    if not order.identifiable:
        reason = "Missing or ambiguous opening-order identity"
    elif missing is not None:
        reason = "First-fill timestamp unavailable or inconsistent with the broker trade date"
    elif archive is None:
        reason = research.status
    elif day not in archive.sessions:
        reason = "Entry date outside archive coverage" if day < min(archive.sessions) or day > max(archive.sessions) else "Entry date absent from archived session calendar"
    elif day not in archive.previous:
        reason = "No preceding archived session"
    else:
        previous = archive.previous[day]
        label, score, *components = archive.sessions[previous]
        if not all(isinstance(v, (int, float)) and isfinite(v) and 0 <= v <= 1 for v in components):
            reason = "Prior session has missing or invalid Market Safety components"
        elif label not in BANDS[:-1] or not isinstance(score, (float, int)) or not isfinite(score):
            reason = "Prior session has an invalid band or score"
        else:
            band = label
    return OrderContext(first, first.source.attributes.get("dateTime"), day, previous, band, score,
                        tuple(components), research.fingerprint, reason, label)


@dataclass(frozen=True)
class WheelAttribution:
    wheel: object
    band: str
    origins: tuple
    lots: tuple
