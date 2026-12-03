"""Economic exposure and candidate links derived from the option replay."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, localcontext
from fractions import Fraction

from engine.execution import EXECUTION_CONTEXT, Cash, Issue, broker_conid, fraction_decimal
from engine.option_contracts import Contract
from engine.options_pnl import OptionRow, OptionsPnl
from engine.realised_pnl import EquityHistory, Lot, RealisedPnl


def strike_requirement(contract: Contract, contracts: Fraction) -> Decimal:
    return fraction_decimal(contracts * Fraction(contract.multiplier) * Fraction(contract.strike))


@dataclass(frozen=True)
class Exposure:
    start: datetime
    end: datetime
    contract: Contract
    contracts: Fraction

    @property
    def shares(self) -> Fraction:
        return self.contracts * Fraction(self.contract.multiplier)

    @property
    def secured_capital(self) -> Decimal:
        return strike_requirement(self.contract, self.contracts)

    @property
    def days(self) -> int:
        return (self.end.date() - self.start.date()).days


@dataclass(frozen=True)
class CapitalTimeline:
    points: tuple[tuple[datetime, Decimal], ...]
    peak: Decimal
    capital_days: Decimal


def capital_timeline(
    intervals: Iterable[Exposure], *, start: datetime | None = None, end: datetime | None = None,
) -> CapitalTimeline:
    """Sweep simultaneous changes as one observation and clip elapsed capital-days."""
    changes = defaultdict(Decimal)
    points = []
    with localcontext(EXECUTION_CONTEXT):
        running = peak = capital_days = Decimal(0)
        for interval in intervals:
            if interval.end <= interval.start or (start is not None and interval.end <= start):
                continue
            if end is not None and interval.start > end:
                continue
            first = max(interval.start, start) if start is not None else interval.start
            last = min(interval.end, end) if end is not None else interval.end
            value = interval.secured_capital
            changes[first] += value
            # Open slices end at the last observable instant. Keep that balance at the chart boundary.
            if end is None or interval.end < end or (interval.end == end and end.time() != time.max):
                changes[interval.end] -= value
            capital_days += value * (last.date() - first.date()).days
        for moment in (start, end):
            if moment is not None:
                changes[moment] += Decimal(0)
        for moment, change in sorted(changes.items()):
            running += change
            peak = max(peak, running)
            points.append((moment, running))
    return CapitalTimeline(tuple(points), peak, capital_days)


@dataclass(frozen=True)
class OptionSlice:
    opening: OptionRow
    terminal: OptionRow | None
    premium: Cash | None
    realised: Cash | None
    exposure: tuple[Exposure, ...]
    issue: Issue | None = None
    interval_uncertain: bool = False

    @property
    def account(self) -> int:
        return self.opening.transaction.account_id

    @property
    def is_short(self) -> bool:
        return self.opening.position == "Short"


def _exposure(opening: OptionRow, quantity: Fraction, end: datetime) -> tuple[Exposure, ...]:
    event = opening.event
    start = event.moment
    adjustment = opening.adjustment
    if adjustment is None:
        return (Exposure(start, end, event.contract, quantity),)
    change = datetime.combine(adjustment.effective, time.min)
    before = (Exposure(start, min(change, end), adjustment.before, quantity),) if start < change else ()
    after = (Exposure(max(change, start), end, adjustment.after, quantity * adjustment.ratio),) if end >= change else ()
    return before + after


def option_slices(result: OptionsPnl, as_of: date) -> tuple[OptionSlice, ...]:
    openings = {
        row.event.source.version_id: row
        for row in result.events
        if row.kind == "Open" and row.event and row.quantity is not None and row.day <= as_of
    }
    inventory = {(row.account_id, row.contract.conid, row.position): row for row in result.inventory}
    matches = defaultdict(list)
    for row in reversed(result.events):
        if row.day is not None and row.day <= as_of:
            for match in row.matches:
                matches[match.opening.source.version_id].append((row, match))

    parts = []
    with localcontext(EXECUTION_CONTEXT):
        for version, opening in openings.items():
            event = opening.event
            total = Fraction(opening.quantity)
            used = Fraction(0)
            for terminal, match in matches[version]:
                quantity = Fraction(match.quantity)
                used += quantity
                realised = match.opening_cash + match.closing_cash if terminal.cash is not None else None
                parts.append(OptionSlice(opening, terminal, match.opening_cash, realised,
                                         _exposure(opening, quantity, terminal.event.moment), terminal.issue))
            if used == total:
                continue
            balance = inventory.get((opening.transaction.account_id, event.contract.conid, event.position))
            coverage = result.coverage[opening.transaction.account_id]
            end = datetime.combine(coverage.through, time.max)
            problem = balance.issue if balance else None
            if problem and problem.moment <= end:
                end = max(event.moment, problem.moment)
            premium = event.cash.share_portion(used, total, total) if event.cash is not None else None
            parts.append(OptionSlice(opening, None, premium, None, _exposure(opening, total - used, end),
                                     problem or opening.issue, interval_uncertain=problem is not None))
    return tuple(parts)


def _stable_lots(history: EquityHistory, key, start, end, *, assigned: bool):
    checkpoints = history.checkpoints.get(key, ())
    initial = ()
    observed = []
    for moment, lots in checkpoints:
        if moment < start:
            initial = lots
        elif moment == start or (moment == end and not assigned):
            return {}
        elif moment < end:
            observed.append(lots)
        else:
            break
    stable = {}
    for lot in initial:
        version = lot.fill.source.version_id
        _, quantity = stable.get(version, (lot, Fraction(0)))
        stable[version] = lot, quantity + lot.remaining
    for lots in observed:
        remaining = defaultdict(Fraction)
        for lot in lots:
            remaining[lot.fill.source.version_id] += lot.remaining
        stable = {
            version: (lot, min(quantity, remaining[version]))
            for version, (lot, quantity) in stable.items()
            if version in remaining
        }
    return stable


def call_cover(
    parts: tuple[OptionSlice, ...], equities: RealisedPnl, options: OptionsPnl,
) -> dict[int, tuple[Lot, ...]]:
    """Find a unique continuing lot set for each eligible call slice."""
    return {indices[0]: tuple(lot for lot, _ in lots)
            for indices, lots in _call_cover(parts, equities, options, closed_pools=False).items()}


def closed_call_pools(
    parts: tuple[OptionSlice, ...], equities: RealisedPnl, options: OptionsPnl,
) -> dict[tuple[int, ...], tuple[tuple[Lot, Fraction], ...]]:
    """Find continuing lots that exactly cover one realised call batch."""
    return _call_cover(parts, equities, options, closed_pools=True)


def _call_cover(parts, equities, options, *, closed_pools):
    history = equities.history
    by_position = defaultdict(list)
    for index, part in enumerate(parts):
        if part.is_short and part.opening.event.contract.put_call == "C":
            for exposure in part.exposure:
                by_position[part.account, exposure.contract.underlying, exposure.contract.currency].append(
                    (index, exposure)
                )
    unknown = defaultdict(list)
    for row in options.events:
        if row.issue is None or row.quantity is not None:
            continue
        for source in row.transaction.versions:
            attrs = source.attributes
            if attrs.get("putCall") == "C":
                conid = broker_conid({"conid": attrs.get("underlyingConid")})
                unknown[row.transaction.account_id, conid].append(row.issue.moment)
    movements = defaultdict(list)
    for result in equities.movements:
        for key in set(result.movement.keys):
            movements[key].append(result.movement.day)

    candidates = {}
    for (account, conid, currency), entries in by_position.items():
        key = account, conid
        if closed_pools:
            batches = defaultdict(list)
            for index, period in entries:
                part = parts[index]
                if (len(part.exposure) == 1 and part.terminal and part.terminal.kind in ("Close", "Expiry")
                        and part.realised is not None and period.start < period.end):
                    batches[period.start, period.end].append((index, period))
            groups = batches.values()
        else:
            groups = (((index, period),) for index, period in entries)
        for batch in groups:
            index, period = batch[0]
            part = parts[index]
            if any(parts[i].issue or parts[i].opening.adjustment or parts[i].opening.event.cash is None
                   for i, _ in batch):
                continue
            indices = tuple(i for i, _ in batch)
            required = sum(p.shares for _, p in batch)
            coverage = equities.coverage[account].through
            if coverage is None or period.end.date() > coverage or history.issue_at(key, period.end):
                continue
            if any(moment <= period.end for moment in (*unknown[key], *unknown[account, ""])):
                continue
            if any(period.start.date() <= day <= period.end.date() for day in movements[key]):
                continue
            assigned = part.terminal is not None and part.terminal.kind == "Assignment"
            stable = [item for item in _stable_lots(history, key, period.start, period.end, assigned=assigned).values()
                      if item[0].fill.currency == currency]
            shares = sum(quantity for _, quantity in stable)
            if (closed_pools or len(stable) > 1) and shares != required:
                continue
            # Competing writes may use the same pool only when its continuing shares cover all concurrent demand.
            peers = [other for other_index, other in entries if other_index not in indices
                     and other.start < period.end and period.start < other.end]
            if any(parts[other_index].issue for other_index, other in entries
                   if other_index not in indices and other.start < period.end and period.start < other.end):
                continue
            starts = {period.start} | {other.start for other in peers if period.start < other.start < period.end}
            peak = max(sum((other.shares for other in peers if other.start <= moment < other.end), Fraction(0))
                       for moment in starts)
            if shares >= required + peak:
                candidates[indices] = tuple(stable)
    return candidates


def roll_candidates(result: OptionsPnl, as_of: date) -> tuple[tuple[OptionRow, OptionRow], ...]:
    groups = defaultdict(list)
    for row in result.events:
        if row.event and row.day <= as_of:
            ref = row.event.source.attributes.get("orderReference")
            if isinstance(ref, str) and ref.strip("0 "):
                groups[row.transaction.account_id, ref, row.event.moment].append(row)
    candidates = []
    for rows in groups.values():
        if len(rows) != 2 or {row.kind for row in rows} != {"Open", "Close"}:
            continue
        close, opening = sorted(rows, key=lambda row: row.kind)
        if any(row.position != "Short" or row.issue or row.quantity is None or row.adjustment for row in rows):
            continue
        old, new = close.event.contract, opening.event.contract
        if ((old.underlying, old.currency, old.put_call) == (new.underlying, new.currency, new.put_call)
                and (old.strike, old.expiry, old.multiplier) != (new.strike, new.expiry, new.multiplier)
                and Fraction(close.event.quantity) * Fraction(old.multiplier)
                == Fraction(opening.event.quantity) * Fraction(new.multiplier)):
            candidates.append((close, opening))
    return tuple(candidates)
