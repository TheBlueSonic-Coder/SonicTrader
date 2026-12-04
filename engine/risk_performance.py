"""Drawdown episodes and size-normalized outcomes from reconciled option orders."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction
from statistics import median

from engine.risk_tail import TAIL_SCOPES, TailAudit, TailDay, summarize_tail
from engine.execution import EXECUTION_CONTEXT
from engine.insight_metrics import Filters, InsightReport, Observation
from engine.insights import Insights
from engine.statement_coverage import DateRange


_SIZE_COHORTS = (
    ("Under 5,000", 0, 5_000),
    ("5,000–under 10,000", 5_000, 10_000),
    ("10,000–under 25,000", 10_000, 25_000),
    ("25,000 and above", 25_000, None),
)


@dataclass(frozen=True)
class RiskDay:
    day: date
    cumulative_pnl: Decimal
    drawdown: Decimal


@dataclass(frozen=True)
class EpisodeContributor:
    symbol: str
    count: int
    net_pnl: Decimal


@dataclass(frozen=True)
class DrawdownEpisode:
    peak_day: date | None
    peak_pnl: Decimal
    trough_day: date
    trough_pnl: Decimal
    depth: Decimal
    recovery_day: date | None
    count: int
    wins: int
    losses: int
    breakeven: int
    contributors: tuple[EpisodeContributor, ...]


@dataclass(frozen=True)
class SeverityOrder:
    symbol: str
    opened: date
    day: date
    initial_strike: Decimal
    pnl: Decimal
    pnl_per_1k: Decimal
    cash_loss_rank: int | None
    normalized_loss_rank: int | None
    entry_dte: int | None
    outcome: str
    contracts: Decimal | None
    order_key: tuple = field(repr=False)


@dataclass(frozen=True)
class SeverityCohort:
    label: str
    count: int
    losses: int
    median_pnl_per_1k: Decimal | None
    weighted_pnl_per_1k: Decimal | None


@dataclass(frozen=True)
class SizeSeverity:
    orders: tuple[SeverityOrder, ...]
    eligible_count: int
    excluded_count: int
    excluded_loss_count: int
    median_initial_strike: Decimal | None
    median_loss_per_1k: Decimal | None
    cash_worst: tuple[SeverityOrder, ...]
    normalized_worst: tuple[SeverityOrder, ...]
    cohorts: tuple[SeverityCohort, ...]


@dataclass(frozen=True)
class RiskIntelligence:
    tail: TailAudit
    drawdown: tuple[RiskDay, ...]
    episodes: tuple[DrawdownEpisode, ...]
    severity: SizeSeverity | None


def risk_intelligence(
    model: Insights,
    *,
    currency: str,
    scope: str = "Written puts",
    start: date | None = None,
    end: date | None = None,
) -> RiskIntelligence:
    """Compare final-close drawdowns and standard written-put size in one selected currency."""
    if scope not in TAIL_SCOPES:
        raise ValueError("Choose an option-order cohort.")
    if end and end > model.as_of:
        raise ValueError("Use a cutoff on or before the projected statement date.")
    filters = Filters(currency, scope, DateRange(start, end or model.as_of))
    return summarize_risk(model.report(filters))


def summarize_risk(report: InsightReport) -> RiskIntelligence:
    tail = summarize_tail(report)
    with localcontext(EXECUTION_CONTEXT):
        drawdown, episodes = _drawdowns(tail.daily, report.completed)
        severity = _size_severity(report.completed) if report.filters.scope == "Written puts" else None
    return RiskIntelligence(tail, drawdown, episodes, severity)


def _drawdowns(
    days: tuple[TailDay, ...], rows: tuple[Observation, ...],
) -> tuple[tuple[RiskDay, ...], tuple[DrawdownEpisode, ...]]:
    by_day: dict[date, list[Observation]] = defaultdict(list)
    for row in rows:
        by_day[row.through].append(row)

    peak_index = -1
    peak_pnl = Decimal()
    trough_index = None
    drawdown = []
    episodes = []

    def episode(trough_index: int, recovery_day: date | None) -> DrawdownEpisode:
        trough = days[trough_index]
        members = [row for day in days[peak_index + 1:trough_index + 1] for row in by_day[day.day]]
        groups: dict[str, list[Observation]] = defaultdict(list)
        for row in members:
            groups[row.underlying].append(row)
        contributors = tuple(sorted((
            EpisodeContributor(
                max(group, key=lambda row: (row.through, row.symbol)).symbol,
                len(group),
                sum((row.pnl for row in group), Decimal()),
            )
            for group in groups.values()
        ), key=lambda row: (row.net_pnl, row.symbol)))
        wins = sum(row.pnl > 0 for row in members)
        losses = sum(row.pnl < 0 for row in members)
        return DrawdownEpisode(
            days[peak_index].day if peak_index >= 0 else None, peak_pnl, trough.day, trough.cumulative_pnl,
            peak_pnl - trough.cumulative_pnl, recovery_day,
            len(members), wins, losses, len(members) - wins - losses, contributors,
        )

    for index, point in enumerate(days):
        depth = max(peak_pnl - point.cumulative_pnl, Decimal())
        drawdown.append(RiskDay(point.day, point.cumulative_pnl, depth))
        if depth > 0:
            if trough_index is None or point.cumulative_pnl < days[trough_index].cumulative_pnl:
                trough_index = index
            continue
        if trough_index is not None:
            episodes.append(episode(trough_index, point.day))
            trough_index = None
        peak_index = index
        peak_pnl = point.cumulative_pnl

    if trough_index is not None:
        episodes.append(episode(trough_index, None))
    return tuple(drawdown), tuple(sorted(episodes, key=lambda row: (-row.depth, row.trough_day)))


def _size_severity(rows: tuple[Observation, ...]) -> SizeSeverity:
    eligible = tuple(row for row in rows if row.capital is not None and row.capital > 0)
    losses = tuple(row for row in eligible if row.pnl < 0)
    ratios = {row.key: Fraction(row.pnl) / Fraction(row.capital) for row in eligible}

    def ranked(metric):
        bucket = {}
        ranks = {}
        for index, row in enumerate(sorted(losses, key=lambda row: (
            metric(row), row.through, row.symbol, repr(row.key),
        )), start=1):
            ranks[row.key] = bucket.setdefault(metric(row), index)
        return ranks

    cash_ranks = ranked(lambda row: row.pnl)
    normalized_ranks = ranked(lambda row: ratios[row.key])
    orders = tuple(
        SeverityOrder(
            row.symbol, row.opened, row.through, row.capital, row.pnl, row.pnl * 1_000 / row.capital,
            cash_ranks.get(row.key), normalized_ranks.get(row.key), row.dte, row.outcome, row.contracts, row.key,
        )
        for row in sorted(eligible, key=lambda row: (row.through, row.symbol, repr(row.key)))
    )
    losing = tuple(row for row in orders if row.pnl < 0)
    cohorts = []
    for label, low, high in _SIZE_COHORTS:
        group = tuple(row for row in orders if row.initial_strike >= low and (high is None or row.initial_strike < high))
        capital = sum(row.initial_strike for row in group)
        cohorts.append(SeverityCohort(
            label, len(group), sum(row.pnl < 0 for row in group),
            median(row.pnl_per_1k for row in group) if group else None,
            1_000 * sum(row.pnl for row in group) / capital if capital else None,
        ))
    return SizeSeverity(
        orders=orders,
        eligible_count=len(orders),
        excluded_count=len(rows) - len(orders),
        excluded_loss_count=sum(row.pnl < 0 for row in rows) - len(losing),
        median_initial_strike=median(row.initial_strike for row in orders) if orders else None,
        median_loss_per_1k=median(row.pnl_per_1k for row in losing) if losing else None,
        cash_worst=tuple(sorted(losing, key=lambda row: row.cash_loss_rank)),
        normalized_worst=tuple(sorted(losing, key=lambda row: row.normalized_loss_rank)),
        cohorts=tuple(cohorts),
    )
