"""Verified previous-close gross short-put overlap before a historical entry."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, localcontext
from typing import Literal

from engine.risk_expiry import expiry_crowding
from engine.broker_activity import broker_day
from engine.execution import EXECUTION_CONTEXT, broker_conid, trade_moment
from engine.insight_metrics import Observation
from engine.insights import Insights
from engine.option_contracts import nonstandard_deliverable
from engine.options_pnl import OptionsPnl, replay_options_pnl
from engine.strategy_options import option_slices
from repository.sonictax_snapshot import Statement


@dataclass(frozen=True)
class EntryOverlap:
    band: Literal["hit", "comparator", "unavailable"]
    prior_date: date | None
    same_underlying_strike_cash: Decimal | None
    total_strike_cash: Decimal | None
    coverage_through: date | None
    underlying_conid: str | None
    reason: str = ""


def _opening_context(order: Observation) -> tuple[date | None, str | None, str]:
    if order.side != "Short" or order.right != "Put" or not order.entries:
        return None, None, "The entry is outside the written-put scope."
    first = order.opened
    if first <= date.min:
        return None, None, "Prior calendar date unavailable."
    before = first - timedelta(days=1)
    if not order.identifiable:
        return before, None, "A verified broker opening-order identity is unavailable."
    underlying = set()
    for entry in order.entries:
        attrs = entry.execution.source.attributes
        instrument = broker_conid({"conid": attrs.get("underlyingConid")})
        underlying.add(instrument)
        when = trade_moment(attrs)
        if when is None or when.date() != entry.day:
            return before, None, "Verified opening-fill timestamps are unavailable."
        if (entry.capital is None or entry.capital <= 0 or entry.quantity <= 0
                or entry.quantity.denominator != 1 or nonstandard_deliverable(attrs)
                or attrs.get("currency") != order.currency or attrs.get("putCall") != "P"
                or entry.execution.transaction.account_id != order.account):
            return before, None, "Supported standard opening terms are unavailable."
    if len(underlying) != 1 or "" in underlying:
        return before, None, "The opening fills do not establish one underlying identity."
    return before, underlying.pop(), ""


def _exposure_index(options: OptionsPnl, statements: tuple[Statement, ...], as_of: date):
    intervals = defaultdict(list)
    suspect_from = {}
    nonstandard = set()
    for row in options.events:
        account = row.transaction.account_id
        if row.issue and row.quantity is None:
            day = min(row.day or date.max, row.issue.moment.date())
            suspect_from[account] = min(suspect_from.get(account, date.max), day)
        if row.event and nonstandard_deliverable(row.event.source.attributes):
            nonstandard.add((account, row.event.contract.conid))
    for inventory in options.inventory:
        if inventory.issue:
            account, day = inventory.account_id, inventory.issue.moment.date()
            suspect_from[account] = min(suspect_from.get(account, date.max), day)
    for statement in statements:
        for transfer in statement.transfers:
            if transfer.attributes.get("assetCategory") == "OPT":
                account = statement.account_id
                day = broker_day(transfer.attributes.get("date")) or date.min
                suspect_from[account] = min(suspect_from.get(account, date.max), day)

    for part in option_slices(options, as_of):
        if not part.is_short or part.opening.event.contract.put_call != "P":
            continue
        for interval in part.exposure:
            contract = interval.contract
            adjustment = part.opening.adjustment
            # Before the effective date the carried interval uses the original
            # terms. At or after it, the bounded replay must prove continuity
            # using only events then available.
            changed_terms = adjustment is not None and interval.start.date() >= adjustment.effective
            exceptional = (changed_terms or part.interval_uncertain or contract.multiplier != 100
                           or contract.strike <= 0 or interval.contracts.denominator != 1
                           or (part.account, contract.conid) in nonstandard)
            intervals[part.account, contract.currency].append((
                interval.start.date(), interval.end.date(), part.terminal is None, contract.expiry,
                contract.underlying, interval.secured_capital, exceptional,
            ))
    return intervals, suspect_from


def _bounded_context(coverage, intervals, suspect_from, account: int, currency: str, prior: date):
    scope = coverage.get(account)
    if (scope is None or scope.opened is None or scope.through is None or not scope.opened <= prior <= scope.through
            or any(gap.start <= prior <= gap.end for gap in scope.gaps)
            or suspect_from.get(account, date.max) <= prior):
        return None
    cash = defaultdict(Decimal)
    for start, end, still_open, expiry, underlying, strike_cash, exceptional in intervals[account, currency]:
        if start <= prior and (prior < end or prior == end and still_open):
            if exceptional or expiry <= prior:
                return None
            cash[underlying] += strike_cash
    return cash


def entry_overlap(model: Insights, observations: Iterable[Observation]) -> dict[tuple, EntryOverlap]:
    """Classify at the prior calendar day's close, before any trading on the entry day.

    Plain supported lifecycles reuse the established FIFO exposure intervals.
    Adjustments and evidence ambiguity use exact date-bounded replays shared by
    entries on that date. Account and currency stay fixed. Gross strike cash is
    contractual exposure before offsets, and does not measure margin.
    """
    results = {}
    pending = defaultdict(list)
    for order in observations:
        prior, underlying, reason = _opening_context(order)
        if prior is not None and order.opened > model.as_of:
            underlying, reason = None, "The opening is after the observation cutoff."
        if prior is None or underlying is None:
            results[order.key] = EntryOverlap("unavailable", prior, None, None, None, underlying, reason)
        else:
            pending[prior].append((order, underlying))
    if not pending:
        return results

    transactions, statements = model.source.history
    options = replay_options_pnl(transactions, statements, as_of=model.as_of)
    intervals, suspect_from = _exposure_index(options, statements, model.as_of)
    with localcontext(EXECUTION_CONTEXT):
        for prior, orders in pending.items():
            exact_options = None
            contexts = {}
            for order, underlying in orders:
                scope = (order.account, order.currency)
                if scope not in contexts:
                    cash = _bounded_context(options.coverage, intervals, suspect_from, *scope, prior)
                    through, reason = prior, ""
                    if cash is None:
                        if exact_options is None:
                            exact_options = replay_options_pnl(transactions, statements, as_of=prior)
                        report = expiry_crowding(exact_options, as_of=prior, account_id=order.account,
                                                 currency=order.currency, statements=statements)
                        account, = report.coverage
                        through, cash = account.through, defaultdict(Decimal)
                        if report.total is None:
                            reason = account.reason or "Prior-close statement coverage is unavailable."
                        elif report.partial:
                            reason = "Prior-close exposure has unresolved or unsupported short-put balances."
                        else:
                            for position in report.positions:
                                cash[position.underlying] += position.strike_cash
                    contexts[scope] = cash, through, reason
                cash, through, reason = contexts[scope]
                if reason:
                    results[order.key] = EntryOverlap("unavailable", prior, None, None, through, underlying, reason)
                    continue
                same = cash.get(underlying, Decimal(0))
                results[order.key] = EntryOverlap("hit" if same else "comparator", prior, same,
                                                 sum(cash.values(), Decimal(0)), through, underlying)
    return results
