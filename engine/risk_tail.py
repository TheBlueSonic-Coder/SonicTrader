"""Descriptive loss and concentration checks on completed option orders."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from statistics import median

from engine.execution import EXECUTION_CONTEXT
from engine.insight_metrics import Filters, InsightReport
from engine.insights import InsightSource
from engine.statement_coverage import DateRange


TAIL_SCOPES = ("Written puts", "Written calls", "All option orders")


@dataclass(frozen=True)
class TailCoverage:
    opened: date | None
    through: date | None
    closed: date | None = None


@dataclass(frozen=True)
class TailOrder:
    day: date
    symbol: str
    pnl: Decimal


@dataclass(frozen=True)
class TailDay:
    day: date
    net_pnl: Decimal
    cumulative_pnl: Decimal
    count: int


@dataclass(frozen=True)
class TailUnderlying:
    symbol: str
    count: int
    net_pnl: Decimal
    remaining_count: int
    remaining_pnl: Decimal | None


@dataclass(frozen=True)
class TailAudit:
    currency: str
    scope: str
    as_of: date
    completed: int
    wins: int
    losses: int
    breakeven: int
    open_count: int
    incomplete_count: int
    diagnostic_count: int
    partial: bool
    coverage: tuple[TailCoverage, ...]
    net_pnl: Decimal | None
    median_win: Decimal | None
    worst_loss: Decimal | None
    loss_to_median_win: Decimal | None
    top_three_loss_share: Decimal | None
    gross_loss: Decimal | None
    underlyings: tuple[TailUnderlying, ...]
    daily: tuple[TailDay, ...]
    worst_orders: tuple[TailOrder, ...]


def tail_audit(
    source: InsightSource,
    *,
    currency: str,
    scope: str = "Written puts",
    as_of: date,
    start: date | None = None,
    account: int | None = None,
) -> TailAudit:
    """Replay the selected date and filter orders by final completion date."""
    if scope not in TAIL_SCOPES:
        raise ValueError("Choose an option-order cohort.")
    filters = Filters(currency, scope, DateRange(start, as_of), account)
    return summarize_tail(source.project(as_of).report(filters))


def summarize_tail(report: InsightReport) -> TailAudit:
    """Group full-life order P&L by final completion day and reconciled underlying."""
    by_day: dict[date, list[Decimal]] = defaultdict(list)
    by_underlying: dict[str, list[TailOrder]] = defaultdict(list)
    gains: list[Decimal] = []
    losing: list[TailOrder] = []
    rows = report.completed
    with localcontext(EXECUTION_CONTEXT):
        for row in rows:
            day = row.through
            if day is None:
                raise ValueError("A completed option order has no completion date.")
            pnl = row.pnl
            order = TailOrder(day, row.symbol, pnl)
            by_day[day].append(pnl)
            by_underlying[row.underlying].append(order)
            if pnl > 0:
                gains.append(pnl)
            elif pnl < 0:
                losing.append(order)

        daily: list[TailDay] = []
        cumulative = Decimal()
        for day, amounts in sorted(by_day.items()):
            subtotal = sum(amounts, Decimal())
            cumulative += subtotal
            daily.append(TailDay(day, subtotal, cumulative, len(amounts)))

        underlyings: list[TailUnderlying] = []
        for group in by_underlying.values():
            subtotal = sum((order.pnl for order in group), Decimal())
            symbol = max(group, key=lambda order: (order.day, order.symbol)).symbol
            remaining_count = len(rows) - len(group)
            underlyings.append(TailUnderlying(
                symbol, len(group), subtotal, remaining_count, cumulative - subtotal if remaining_count else None,
            ))
        underlyings.sort(key=lambda row: (-row.net_pnl, row.symbol))

        losing.sort(key=lambda order: (order.pnl, order.day, order.symbol))
        worst_orders = tuple(losing[:3])
        worst_loss = losing[0].pnl if losing else None
        gross_loss = -sum((order.pnl for order in losing), Decimal()) if rows else None
        median_win = median(gains) if gains else None
        return TailAudit(
            currency=report.filters.currency,
            scope=report.filters.scope,
            as_of=report.as_of,
            completed=len(rows),
            wins=len(gains),
            losses=len(losing),
            breakeven=len(rows) - len(gains) - len(losing),
            open_count=sum(row.status == "Ongoing" for row in report.observations),
            incomplete_count=sum(row.status == "Incomplete" for row in report.observations),
            diagnostic_count=len(report.diagnostics),
            partial=report.partial,
            coverage=tuple(TailCoverage(value.opened, value.through,
                                        value.closed if value.closed_before(report.as_of) else None)
                           for value in report.coverage.values()),
            net_pnl=cumulative if rows else None,
            median_win=median_win,
            worst_loss=worst_loss,
            loss_to_median_win=-worst_loss / median_win if worst_loss is not None and median_win else None,
            top_three_loss_share=-sum((order.pnl for order in worst_orders), Decimal()) / gross_loss if gross_loss else None,
            gross_loss=gross_loss,
            underlyings=tuple(underlyings),
            daily=tuple(daily),
            worst_orders=worst_orders,
        )
