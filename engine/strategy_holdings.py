"""Premium-adjusted holdings over the wheel's remaining FIFO slices."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
import json

from engine.execution import EXECUTION_CONTEXT, Cash, per_share, trade_moment
from engine.options_pnl import OptionsPnl
from engine.realised_pnl import RealisedPnl
from engine.strategies import Execution, Strategies, StrategyRow
from engine.strategy_options import OptionSlice, closed_call_pools
from repository.sonictax_snapshot import broker_key
from repository.strategy_decisions import CoveredCallDecision


@dataclass(frozen=True)
class CoveredCall:
    decision: CoveredCallDecision
    account: int
    underlying: str
    currency: str
    parts: tuple[OptionSlice, ...]
    lots: tuple[tuple[Execution, Fraction], ...]
    allocations: tuple[tuple[StrategyRow, Cash], ...]
    realised: Cash

    @property
    def shares(self) -> Fraction:
        return sum((quantity for _, quantity in self.lots), Fraction())


def _effective_cost(cost: Decimal | None, pnl: Decimal | None) -> Decimal | None:
    if cost is None or pnl is None:
        return None
    with localcontext(EXECUTION_CONTEXT):
        return cost - pnl


@dataclass(frozen=True)
class HoldingLot:
    row: StrategyRow
    net_put_premium: Decimal | None
    covered_call_pnl: Decimal | None = None

    @property
    def stock_cost(self) -> Decimal | None:
        return self.row.stock_cost

    @property
    def stock_entry(self) -> Decimal | None:
        return per_share(self.row.stock_cost, self.row.shares)

    @property
    def adjusted_cost(self) -> Decimal | None:
        if self.row.issues or self.row.stock_cost is None or self.net_put_premium is None:
            return None
        with localcontext(EXECUTION_CONTEXT):
            return self.row.stock_cost - self.net_put_premium

    @property
    def adjusted_entry(self) -> Decimal | None:
        return per_share(self.adjusted_cost, self.row.shares)

    @property
    def wheel_cost(self) -> Decimal | None:
        return _effective_cost(self.adjusted_cost, self.covered_call_pnl)

    @property
    def wheel_entry(self) -> Decimal | None:
        return per_share(self.wheel_cost, self.row.shares)


@dataclass(frozen=True)
class Holding:
    underlying: str
    instrument: str
    currency: str
    lots: tuple[HoldingLot, ...]
    shares: Fraction
    stock_cost: Decimal | None
    net_put_premium: Decimal | None
    adjusted_cost: Decimal | None
    covered_call_pnl: Decimal | None = None

    @property
    def cutoffs(self) -> tuple[date, ...]:
        return tuple(sorted({lot.row.through for lot in self.lots if lot.row.through is not None}))

    @property
    def stock_entry(self) -> Decimal | None:
        return per_share(self.stock_cost, self.shares)

    @property
    def adjusted_entry(self) -> Decimal | None:
        return per_share(self.adjusted_cost, self.shares)

    @property
    def wheel_cost(self) -> Decimal | None:
        return _effective_cost(self.adjusted_cost, self.covered_call_pnl)

    @property
    def wheel_entry(self) -> Decimal | None:
        return per_share(self.wheel_cost, self.shares)


def _lot(row: StrategyRow, analysis: Strategies, call_cash: Cash | None) -> HoldingLot:
    # The legacy effective entry indicates that the matched put cash covers the
    # whole lot. Read the allocated cash directly before applying today's share count.
    amounts = []
    if row.effective_entry is not None:
        for item in row.contributions:
            if item.measure != "options" or item.option_slice is None:
                continue
            part = analysis.options[item.option_slice]
            if (part.is_short and part.opening.event.contract.put_call == "P"
                    and part.terminal and part.terminal.kind == "Assignment"):
                amounts.append(item.cash)
    return HoldingLot(row, sum(amounts, Cash()).net if amounts else None, call_cash.net if call_cash else None)


def _total(amounts: Iterable[Decimal | None]) -> Decimal | None:
    total = Decimal(0)
    with localcontext(EXECUTION_CONTEXT):
        for amount in amounts:
            if amount is None:
                return None
            total += amount
    return total


def summarize_holdings(
    rows: Iterable[StrategyRow], analysis: Strategies, *, account: int | None = None,
    underlying: str | None = None, currency: str | None = None, covered_calls: Iterable[CoveredCall] = (),
) -> tuple[Holding, ...]:
    by_row = defaultdict(Cash)
    for call in covered_calls:
        for row, cash in call.allocations:
            by_row[id(row)] += cash
    grouped = defaultdict(list)
    for row in rows:
        if (row.kind == "Assignment-linked holding" and row.shares
                and (account is None or row.account == account)
                and (underlying is None or row.underlying == underlying)
                and (currency is None or row.currency == currency)):
            grouped[row.underlying, row.currency].append(_lot(row, analysis, by_row.get(id(row))))

    holdings = []
    for (underlying_id, denomination), items in grouped.items():
        lots = tuple(sorted(items, key=lambda lot: (lot.row.start, lot.row.account,
                                                   lot.row.stock_origin.transaction.broker_id), reverse=True))
        call_pnl = [lot.covered_call_pnl for lot in lots if lot.covered_call_pnl is not None]
        holdings.append(Holding(
            underlying_id, lots[0].row.instrument, denomination, lots,
            sum((lot.row.shares for lot in lots), Fraction()), _total(lot.row.stock_cost for lot in lots),
            _total(lot.net_put_premium for lot in lots), _total(lot.adjusted_cost for lot in lots),
            _total(call_pnl) if call_pnl else None,
        ))
    return tuple(sorted(holdings, key=lambda holding: (holding.instrument, holding.currency, holding.underlying)))


def _evidence(transaction, source):
    return (broker_key(transaction), source.action_id, {k: v for k, v in source.attributes.items() if k != "rtn"})


def build_covered_calls(
    rows: Iterable[StrategyRow], analysis: Strategies, equity: RealisedPnl, options: OptionsPnl,
    claimed_openings: set[tuple[str, ...]],
) -> tuple[CoveredCall, ...]:
    """Offer complete, independently revalidatable call and share pools."""
    by_origin = defaultdict(list)
    for row in rows:
        by_origin[row.stock_origin.source.version_id].append(row)

    result = []
    for indices, pool in closed_call_pools(analysis.options, equity, options).items():
        parts = tuple(sorted((analysis.options[i] for i in indices),
                             key=lambda p: (broker_key(p.opening.transaction), broker_key(p.terminal.transaction))))
        first = parts[0]
        exposure = first.exposure[0]
        if any(broker_key(p.opening.transaction) in claimed_openings for p in parts):
            continue
        weights, lots, lot_evidence = [], [], []
        for lot, shares in sorted(pool, key=lambda item: broker_key(item[0].fill.transaction)):
            fill = lot.fill
            event = fill.option_event
            if (fill.transaction.account_id != first.account or event is None or event.kind != "Assignment"
                    or event.contract.put_call != "P"):
                break
            successors = []
            for row in by_origin[fill.source.version_id]:
                if row.kind == "Assignment-linked holding":
                    successors.append(row)
                elif row.through >= exposure.end.date():
                    sale = next(item for item in row.executions if item.label == "Stock disposal")
                    moment = trade_moment(sale.source.attributes)
                    if row.through > exposure.end.date() or (moment is not None and moment > exposure.end):
                        successors.append(row)
            if sum((row.original_shares for row in successors), Fraction()) != shares * lot.origin_per_share:
                break
            weights.extend((row, row.original_shares / lot.origin_per_share) for row in successors)
            lots.append((Execution("Covered stock acquisition", fill.transaction, fill.source), shares))
            lot_evidence.append((_evidence(fill.transaction, fill.source), _evidence(event.transaction, event.source),
                                 str(shares), str(lot.origin_per_share)))
        else:
            call_evidence = [(_evidence(p.opening.transaction, p.opening.event.source),
                              _evidence(p.terminal.transaction, p.terminal.event.source),
                              str(p.exposure[0].contracts)) for p in parts]
            identity = sha256(json.dumps((call_evidence, lot_evidence), sort_keys=True).encode()).hexdigest()
            instrument = first.opening.event.source.attributes.get("underlyingSymbol") or exposure.contract.underlying
            notice = CoveredCallDecision(identity, "confirmed", instrument, exposure.end.date())
            cash = sum((part.realised for part in parts), Cash())
            total = sum((quantity for _, quantity in weights), Fraction())
            allocated, before = [], Fraction()
            for row, quantity in weights:
                allocated.append((row, cash.share_portion(before, before + quantity, total)))
                before += quantity
            result.append(CoveredCall(notice, first.account, analysis.option_underlyings[indices[0]],
                                      exposure.contract.currency, parts, tuple(lots), tuple(allocated), cash))
    return tuple(sorted(result, key=lambda call: (call.decision.closed, call.decision.instrument, call.decision.id),
                        reverse=True))
