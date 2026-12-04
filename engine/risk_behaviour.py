"""Historical behaviour comparisons with explicit entry and outcome clocks."""

from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, localcontext
from statistics import median

from engine.risk_entry_credit import ENTRY_CREDIT_BANDS, first_entry_credits
from engine.risk_overlap import entry_overlap
from engine.execution import EXECUTION_CONTEXT, trade_moment
from engine.insight_metrics import Filters
from engine.statement_coverage import DateRange


@dataclass(frozen=True)
class Pattern:
    label: str
    groups: tuple[str, str]
    definition: str
    timing: str
    limitations: str


PATTERNS = {
    "overlap": Pattern(
        "Existing short-put exposure", ("Prior exposure", "Verified zero"),
        "Same-account standard short-put strike cash on this underlying at the preceding calendar-day close.",
        "The preceding close comes before entry. The snapshot reconstructs it from verified executions.",
        "Gross strike cash excludes margin, other assets and offsetting legs. Different underlyings can still move together.",
    ),
    "credit": Pattern(
        "First-fill credit", (ENTRY_CREDIT_BANDS[1], ENTRY_CREDIT_BANDS[0]),
        "Net premium divided by gross strike cash for the first evidenced execution timestamp. "
        "The 2% breakpoint comes from existing Trade Insights.",
        "Known once that first execution batch filled. Historical fills do not establish the quote before execution.",
        "Credit mixes contract tenor, underlying, market conditions and trade selection. The cutoff is a comparison, rather than a rule.",
    ),
}
PERIODS = ("Earlier", "Later")


@dataclass(frozen=True)
class ReviewedOrder:
    symbol: str
    underlying: str
    started: date
    closed: date | None
    deadline: date | None
    band: str | None
    observed: Decimal | None
    reference_day: date | None
    reason: str
    outcome_reason: str
    pnl: Decimal | None
    strike_cash: Decimal | None
    dte: int | None
    opening_reference: str


@dataclass(frozen=True)
class BehaviourGroup:
    label: str
    closed: tuple[ReviewedOrder, ...]
    opened: int
    losses: int
    net: Decimal | None
    median_loss: Decimal | None
    worst_loss: Decimal | None
    pooled_per_1000: Decimal | None
    gross_loss_per_1000: Decimal | None
    pooled_count: int
    median_dte: Decimal | int | float | None

    @property
    def loss_fraction(self) -> float | None:
        return self.losses / len(self.closed) if self.closed else None


@dataclass(frozen=True)
class BehaviourWindow:
    label: str
    groups: tuple[BehaviourGroup, ...]
    unknown: tuple[ReviewedOrder, ...]
    orders: tuple[ReviewedOrder, ...]

    @property
    def without_outcome(self) -> int:
        return sum(order.pnl is None for order in self.orders)


@dataclass(frozen=True)
class BehaviourReport:
    pattern_key: str
    pattern: Pattern
    split: date
    cutoff: date
    currency: str
    orders: tuple[ReviewedOrder, ...]

    def shared_underlyings(self) -> set[str]:
        earlier, later = set(), set()
        for order in self.orders:
            if order.band is not None and order.pnl is not None:
                (earlier if order.started < self.split else later).add(order.underlying)
        return earlier & later

    def busiest_underlying(self) -> str | None:
        counts = Counter(order.underlying for order in self.orders if order.band is not None and order.pnl is not None)
        return min(counts, key=lambda key: (-counts[key], key), default=None)

    def windows(self, underlying: str | None = None, *, shared_only: bool = False,
                omit_busiest: bool = False, common_groups: bool = False) -> tuple[BehaviourWindow, ...]:
        shared = self.shared_underlyings() if shared_only else None
        omitted = self.busiest_underlying() if omit_busiest else None
        selected = tuple(order for order in self.orders
                         if (underlying is None or order.underlying == underlying)
                         and (shared is None or order.underlying in shared) and order.underlying != omitted)
        buckets = (
            tuple(order for order in selected if order.started < self.split),
            tuple(order for order in selected if order.started >= self.split),
        )
        if common_groups:
            groups = self.pattern.groups
            shared_by_group = tuple(
                {order.underlying for order in rows if order.pnl is not None and order.band == groups[0]}
                & {order.underlying for order in rows if order.pnl is not None and order.band == groups[1]}
                for rows in buckets
            )
            buckets = tuple(tuple(order for order in rows if order.underlying in support)
                            for rows, support in zip(buckets, shared_by_group))
        with localcontext(EXECUTION_CONTEXT):
            return tuple(BehaviourWindow(
                label,
                tuple(_group(name, tuple(order for order in orders if order.band == name)) for name in self.pattern.groups),
                tuple(order for order in orders if order.band is None),
                orders,
            ) for label, orders in zip(PERIODS, buckets))


def _group(label: str, orders: tuple[ReviewedOrder, ...]) -> BehaviourGroup:
    closed = tuple(order for order in orders if order.pnl is not None)
    normalized = tuple(order for order in closed if order.strike_cash is not None and order.strike_cash > 0)
    loss_amounts = tuple(order.pnl for order in closed if order.pnl < 0)
    durations = tuple(order.dte for order in closed if order.dte is not None)
    denominator = sum(order.strike_cash for order in normalized)
    return BehaviourGroup(
        label, closed, len(orders), len(loss_amounts),
        sum((order.pnl for order in closed), Decimal()) if closed else None,
        median(loss_amounts) if loss_amounts else None, min(loss_amounts, default=None),
        1000 * sum(order.pnl for order in normalized) / denominator if denominator else None,
        -1000 * sum(order.pnl for order in normalized if order.pnl < 0) / denominator if denominator else None,
        len(normalized),
        median(durations) if durations else None,
    )


def _outcome(order, deadline: date | None) -> tuple[Decimal | None, str]:
    if deadline is None:
        return None, "Account follow-up unavailable"
    if any(entry.expiry is None for entry in order.entries):
        return None, "Contract expiry unavailable"
    if max(entry.expiry for entry in order.entries) > deadline:
        return None, "Contract expiry extends past verified follow-up"
    if order.status != "Completed" or order.through is None or order.through > deadline:
        return None, "Completed option cash unavailable by the period cutoff"
    return order.pnl, ""


def behaviour_report(model, *, currency: str, pattern: str, split: date) -> BehaviourReport:
    """Reuse reviewed opening orders while bounding each outcome to its own period."""
    definition = PATTERNS[pattern]
    source = model.report(Filters(currency, "Written puts", DateRange(end=model.as_of)))
    if pattern == "credit":
        evidence = first_entry_credits(model)
    else:
        evidence = entry_overlap(model, source.observations)
    original = {row.key: row for row in model.options}
    rows = []
    for order in source.observations:
        detail = evidence.get(order.key)
        entry = order.opened
        period_end = min(model.as_of, split - timedelta(days=1)) if entry < split else model.as_of
        coverage = source.coverage.get(order.account)
        through = coverage.through if coverage is not None else None
        deadline = min(period_end, through) if through is not None else None
        pnl, outcome_reason = _outcome(order, deadline)
        band, observed, reference_day = None, None, None
        whole = original.get(order.key)
        if whole is not None and whole.strategy in ("Confirmed vertical leg", "Partly attributed to vertical"):
            reason = "The opening order was attributed in whole or part to a confirmed vertical."
        elif detail is None:
            reason = "Opening context unavailable"
        else:
            reason = detail.reason
            if pattern == "credit":
                observed, reference_day = detail.rate, detail.entry_day
                if detail.band in definition.groups:
                    band = detail.band
            else:
                observed, reference_day = detail.same_underlying_strike_cash, detail.prior_date
                if detail.band in ("hit", "comparator"):
                    band = definition.groups[0 if detail.band == "hit" else 1]
        close = order.through if pnl is not None else None
        opening = whole.entries if whole is not None else order.entries
        refs = set(detail.source_versions) if pattern == "credit" and detail is not None and band is not None else set()
        if not refs:
            times = tuple((entry, trade_moment(entry.execution.source.attributes)) for entry in opening)
            earliest = min((time for _, time in times if time is not None), default=None)
            refs = {entry.execution.source.version_id for entry, time in times if time == earliest}
        references = sorted({entry.execution.transaction.broker_id for entry in opening
                             if entry.execution.source.version_id in refs})
        rows.append(ReviewedOrder(
            order.symbol, order.underlying, entry, close, deadline, band, observed, reference_day, reason,
            outcome_reason, pnl, order.capital, order.dte, ", ".join(references) or "Unavailable",
        ))
    rows.sort(key=lambda order: (order.started, order.symbol, order.opening_reference), reverse=True)
    return BehaviourReport(pattern, definition, split, model.as_of, currency, tuple(rows))
