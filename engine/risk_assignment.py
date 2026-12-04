"""Assignment-stock follow-through over verified option and equity attribution."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction

from engine.execution import EXECUTION_CONTEXT
from engine.insight_metrics import Filters, Observation
from engine.insights import Insights


@dataclass(frozen=True)
class AssignmentCash:
    put: Decimal | None = None
    equity: Decimal | None = None
    call_away: Decimal | None = None
    confirmed_calls: Decimal | None = None
    combined: Decimal | None = None
    booked: Decimal | None = None


@dataclass(frozen=True)
class AssignmentLineage:
    key: tuple
    symbol: str
    assignment_day: date | None
    through: date | None
    status: str
    exit_route: str
    original_shares: Fraction | None
    remaining_shares: Fraction | None
    opening_orders: int
    cash: AssignmentCash
    issues: tuple[str, ...]


@dataclass(frozen=True)
class AssignmentFollowThrough:
    as_of: date
    currency: str
    assigned_orders: int
    completed_orders: int
    ongoing_orders: int
    incomplete_orders: int
    unlinked_orders: int
    partially_linked_orders: int
    ambiguous_deliveries: int
    completed: int
    ongoing: int
    incomplete: int
    positive_put_negative_combined: int
    completed_totals: AssignmentCash
    ongoing_booked: Decimal | None
    lineages: tuple[AssignmentLineage, ...]
    partial: bool


def _delivery_versions(row: Observation) -> set[int]:
    return {stock.stock_origin.source.version_id for stock in row.stocks if stock.stock_origin is not None}


def _exit_route(row: Observation, status: str) -> str:
    if status != "Completed":
        return "Stock still held" if status == "Ongoing" else "Unresolved"
    kinds = {stock.kind for stock in row.stocks}
    if kinds == {"Wheel call-away"}:
        return "Call-away"
    return "Mixed stock exits" if "Wheel call-away" in kinds else "Other stock exit"


def _lineage(model: Insights, row: Observation, opening_orders: int) -> AssignmentLineage:
    status = row.status
    issues = set(row.issues)
    cash = AssignmentCash()
    assigned = {stock.start for stock in row.stocks}
    assignment_day = next(iter(assigned)) if len(assigned) == 1 else None
    if assignment_day is None or row.through is None or row.through < assignment_day:
        issues.add("Assignment or follow-through date is unavailable.")
    quantities = [stock.original_shares for stock in row.stocks]
    if not quantities or any(quantity is None or quantity <= 0 for quantity in quantities):
        issues.add("Assigned stock quantities are unavailable.")
    held = [stock.shares for stock in row.stocks if stock.kind == "Assignment-linked holding"]
    if any(quantity is None or quantity <= 0 for quantity in held):
        issues.add("Current held stock quantities are unavailable.")
    if issues:
        status = "Incomplete"
    if status != "Incomplete":
        components, _ = model.wheel_details(row)
        if "Realised put premium" not in components:
            issues.add("Attributed put cash is unavailable.")
        if any(stock.kind != "Assignment-linked holding" for stock in row.stocks) and "Realised equity P&L" not in components:
            issues.add("Attributed stock exit cash is unavailable.")
        if issues:
            status = "Incomplete"
        else:
            put, equity, call_away, confirmed = (
                components[name].net if name in components else None
                for name in ("Realised put premium", "Realised equity P&L", "Call-away option P&L",
                             "Confirmed covered-call P&L")
            )
            booked = sum((part.net for part in components.values()), Decimal(0))
            if booked != row.pnl:
                raise ValueError("Assignment components do not reconcile to the verified booked result.")
            cash = AssignmentCash(put, equity or Decimal(0), call_away or Decimal(0), confirmed,
                                  booked if status == "Completed" else None, booked)
    original = sum(quantities, Fraction()) if status != "Incomplete" else None
    remaining = sum(held, Fraction()) if status != "Incomplete" else None
    return AssignmentLineage(row.key, row.symbol, assignment_day, row.through, status, _exit_route(row, status),
                             original, remaining, opening_orders, cash, tuple(sorted(issues)))


def _sum_available(values) -> Decimal | None:
    known = [value for value in values if value is not None]
    return sum(known, Decimal(0)) if known else None


def assignment_followthrough(
    model: Insights, *, currency: str, account: int | None = None,
) -> AssignmentFollowThrough:
    """Compare booked put and stock cash on uniquely linked stock acquisition lineages.

    The source population is the existing Written puts scope, after confirmed
    spread attribution. Any supported assigned quantity qualifies an opening
    order, regardless of how other contracts from that order ended. Visible
    lineages retain their entire confirmed stock and cash allocation. Account
    scope follows the acquisition and permits later reviewed custody movement.
    """
    report = model.report(Filters(currency, "Written puts", account=account))
    orders = tuple(order for order in report.observations if order.terminals["Assignment"] > 0)
    wheels = tuple(row for row in model.strategies if row.strategy == "Wheel" and row.currency == currency
                   and (account is None or row.account == account))
    by_delivery = defaultdict(set)
    for wheel in wheels:
        for version in _delivery_versions(wheel):
            by_delivery[version].add(wheel.key)

    candidate_versions = set().union(*(order.delivery_ids for order in orders))
    candidate_keys = set().union(*(by_delivery[version] for version in candidate_versions))
    ambiguous = {version for version, keys in by_delivery.items() if len(keys) > 1 and keys & candidate_keys}
    conflicts = set().union(*(by_delivery[version] for version in ambiguous))
    linked_orders = defaultdict(set)
    unlinked = partially_linked = 0
    for order in orders:
        supports = {key for version in order.delivery_ids for key in by_delivery[version] if key not in conflicts}
        unlinked += not supports
        if supports:
            for key in supports:
                linked_orders[key].add(order.key)
            partially_linked += any(not (by_delivery[version] & supports) for version in order.delivery_ids)

    with localcontext(EXECUTION_CONTEXT):
        lineages = tuple(sorted(
            (_lineage(model, wheel, len(linked_orders[wheel.key])) for wheel in wheels if wheel.key in linked_orders),
            key=lambda item: (item.assignment_day or date.min, item.symbol), reverse=True,
        ))
        completed = tuple(item.cash for item in lineages if item.status == "Completed")
        ongoing = tuple(item.cash for item in lineages if item.status == "Ongoing")
        incomplete = len(lineages) - len(completed) - len(ongoing)
        totals = AssignmentCash(
            _sum_available(item.put for item in completed),
            _sum_available(item.equity for item in completed),
            _sum_available(item.call_away for item in completed),
            _sum_available(item.confirmed_calls for item in completed),
            _sum_available(item.combined for item in completed),
            _sum_available(item.booked for item in completed),
        )
        flips = sum(item.put > 0 and item.combined < 0 for item in completed)
        ongoing_booked = _sum_available(item.booked for item in ongoing)

    return AssignmentFollowThrough(
        model.as_of, currency, len(orders), sum(order.status == "Completed" for order in orders),
        sum(order.status == "Ongoing" for order in orders), sum(order.status == "Incomplete" for order in orders),
        unlinked, partially_linked, len(ambiguous), len(completed), len(ongoing), incomplete, flips, totals,
        ongoing_booked, lineages, bool(report.partial or unlinked or partially_linked or ambiguous or incomplete),
    )
