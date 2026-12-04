"""Assess account history from verified broker statement intervals."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta

from engine.broker_activity import broker_day
from engine.execution import event_day
from repository.sonictax_snapshot import History, Statement, StatementRef


_DAY = timedelta(days=1)


@dataclass(frozen=True)
class DateRange:
    start: date | None = None
    end: date | None = None

    def __post_init__(self):
        if self.start and self.end and self.start > self.end:
            raise ValueError("From date must be on or before To date.")

    def contains(self, day: date) -> bool:
        return (self.start is None or day >= self.start) and (self.end is None or day <= self.end)

    @classmethod
    def for_preset(cls, preset: str, today: date) -> "DateRange":
        month = today.replace(day=1)
        year = month.replace(month=1)
        if preset == "month":
            return cls(month, today)
        if preset == "previous-month":
            end = month - _DAY
            return cls(end.replace(day=1), end)
        if preset == "year":
            return cls(year, today)
        if preset == "previous-year":
            end = year - _DAY
            return cls(end.replace(month=1, day=1), end)
        return cls()


@dataclass(frozen=True)
class WeekendGap:
    start: date
    end: date
    earlier: StatementRef
    later: StatementRef


@dataclass(frozen=True)
class Coverage:
    opened: date | None
    through: date | None
    gaps: tuple[WeekendGap, ...] = ()
    evidence: tuple[StatementRef, ...] = ()
    limitation: str = ""
    closed: date | None = None

    def closed_before(self, day: date) -> bool:
        return self.closed is not None and self.closed < day

    def covers_period(self, period: DateRange, as_of: date) -> bool:
        if period.start is not None and self.closed_before(period.start):
            return True
        end = period.end or as_of
        required_through = min(end, self.closed) if self.closed is not None else end
        return self.through is not None and self.through >= required_through

    def gaps_for(self, closing_day: date) -> tuple[WeekendGap, ...]:
        return tuple(
            replace(gap, end=min(gap.end, closing_day))
            for gap in self.gaps if gap.start <= closing_day
        )


def assess_coverage(
    statements: list[Statement], activity_days: set[date | None], through: date, as_of: date,
) -> Coverage:
    """Find the verified continuous prefix from account opening through the requested day."""
    evidence = tuple(statement.source for statement in statements)
    opening_days = {broker_day(statement.opened) for statement in statements if statement.opened}
    if len(opening_days) != 1 or None in opening_days:
        return Coverage(None, None, evidence=evidence, limitation="A consistent broker account opening date is unavailable.")
    opened = opening_days.pop()
    if any(day is not None and day < opened for day in activity_days):
        return Coverage(None, None, evidence=evidence, limitation="Broker activity predates the reported account opening.")

    periods = []
    for statement in statements:
        first, last = broker_day(statement.start), broker_day(statement.end)
        if first is None or last is None or last < first:
            return Coverage(opened, None, evidence=evidence, limitation="A broker statement has invalid coverage dates.")
        if statement.has_transfers:
            periods.append((first, last, statement.source))
    limit = min(through, as_of)
    if limit < opened:
        return Coverage(opened, None, evidence=evidence, limitation="The account opening falls after the calculation date.")
    covered = None
    previous = None
    gaps = []
    for first, last, provenance in sorted(periods, key=lambda period: period[:2]):
        start = max(opened, first)
        if last < start or (covered is not None and last <= covered):
            continue
        if covered is None and start != opened:
            break
        if covered is not None and start > covered + _DAY:
            gap_start, gap_end = covered + _DAY, start - _DAY
            span = (gap_end - gap_start).days + 1
            weekend = span <= 2 and all((gap_start + _DAY * offset).weekday() >= 5 for offset in range(span))
            if (not weekend or first > as_of or None in activity_days
                    or any(gap_start <= day <= gap_end for day in activity_days)):
                break
            if gap_start <= limit:
                gaps.append(WeekendGap(gap_start, min(gap_end, limit), previous, provenance))
        covered, previous = min(last, limit), provenance
        if covered >= limit:
            break
    limitation = ""
    if covered is None:
        limitation = "Statement coverage with explicit transfer evidence does not start at account opening."
    elif covered < through:
        limitation = f"Verified statement coverage ends on {covered.isoformat()}."
    return Coverage(opened, covered, tuple(gaps), evidence, limitation)


def verified_account_closures(history: History, confirmed: dict[str, date] | None = None) -> dict[int, date]:
    """Resolve explicit closure dates against the full source, independent of a replay cutoff."""
    transactions, statements = history
    dates = defaultdict(set)
    for statement in statements:
        if statement.closed.strip():
            dates[statement.account_id].add(broker_day(statement.closed))
    closures = {account: next(iter(days)) for account, days in dates.items() if len(days) == 1 and None not in days}
    if confirmed:
        for statement in statements:
            if statement.account_id not in dates and statement.broker_account in confirmed:
                closures[statement.account_id] = confirmed[statement.broker_account]
    if not closures:
        return {}

    for statement in statements:
        account = statement.account_id
        if (closed := closures.get(account)) is None:
            continue
        opened = broker_day(statement.opened)
        if (opened is not None and opened > closed) or any(
            (day := broker_day(row.attributes.get("date"))) is None or day > closed for row in statement.transfers
        ):
            del closures[account]
    for transaction in transactions:
        account = transaction.account_id
        if (closed := closures.get(account)) is not None and any(
            (day := event_day(transaction.kind, version.attributes)) is None or day > closed
            for version in transaction.versions
        ):
            del closures[account]
    return closures


def with_account_closures(coverage: dict[int, Coverage], closures: dict[int, date]) -> dict[int, Coverage]:
    return {account: replace(item, closed=closures[account]) if account in closures else item
            for account, item in coverage.items()}
