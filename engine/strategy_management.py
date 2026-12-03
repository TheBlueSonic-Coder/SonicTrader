"""Position summaries and vertical-spread attribution over the verified replays."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from engine.broker_activity import broker_day
from engine.execution import EXECUTION_CONTEXT, Cash, Issue, fraction_decimal, trade_moment
from engine.option_contracts import Contract, nonstandard_deliverable
from engine.options_pnl import OptionRow, OptionsPnl
from engine.realised_pnl import RealisedPnl
from engine.strategy_holdings import CoveredCall, Holding, build_covered_calls, summarize_holdings
from engine.strategies import (
    Contribution, Execution, Performance, Strategies, StrategyRow, UnderlyingIdentity, _option_evidence,
    _stock_row, _stock_slices, _unique_executions, load_performance_replays, project_strategies, underlying_identity,
)
from repository.sonictax_snapshot import History, broker_key, reference_key
from repository.strategy_decisions import (
    OpeningClaim, StrategyDecision, StrategyDecisionError, StrategyDecisions, load_strategy_decisions,
)


BrokerKey = tuple[str, ...]
_STOCK_HOLDINGS = {"Assignment-linked holding", "Exercise-linked holding"}


def _digest(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Opening:
    row: OptionRow
    claim: OpeningClaim

    @property
    def contract(self) -> Contract:
        return self.row.event.contract


@dataclass(frozen=True)
class Candidate:
    decision: StrategyDecision
    kind: str
    reason: str


@dataclass(frozen=True)
class ReviewDecision:
    decision: StrategyDecision
    reason: str


@dataclass(frozen=True)
class Payoff:
    points: tuple[tuple[Decimal, Decimal], ...]
    maximum_profit: Decimal
    maximum_loss: Decimal
    breakeven: Decimal | None
    zero_plateau: bool = False


@dataclass(frozen=True)
class Leg:
    opening: Execution
    terminal: Execution | None
    delivery: Execution | None
    contract: Contract
    side: str
    original_quantity: Fraction
    quantity: Fraction
    end: date
    cash: Cash | None
    issue: Issue | None = None
    related: tuple[Execution, ...] = ()


@dataclass(frozen=True)
class Position:
    id: str
    kind: str
    instrument: str
    underlying: str
    account: int
    currency: str
    opened: date
    through: date
    status: str
    evidence: str
    contributions: tuple[Contribution, ...]
    legs: tuple[Leg, ...] = ()
    stock: tuple[StrategyRow, ...] = ()
    entry: Cash | None = None
    payoff: Payoff | None = None
    expiry: date | None = None
    issue: str = ""

    @property
    def holding_days(self) -> int:
        return (self.through - self.opened).days

    @property
    def open_legs(self) -> tuple[Leg, ...]:
        return tuple(leg for leg in self.legs if leg.terminal is None)

    @property
    def remaining_options(self) -> dict[str, Fraction]:
        quantities = defaultdict(Fraction)
        for leg in self.open_legs:
            quantities[leg.side] += leg.quantity
        return dict(quantities)

    @property
    def matched_units(self) -> Fraction:
        legs = self.open_legs
        if not self.payoff or not legs or any(leg.issue for leg in legs):
            return Fraction()
        terms = {replace(leg.contract, conid="", strike=Decimal(0)) for leg in legs}
        strikes = {side: {leg.contract.strike for leg in legs if leg.side == side} for side in ("Long", "Short")}
        if (len(terms) != 1 or any(len(values) != 1 for values in strikes.values())
                or strikes["Long"] == strikes["Short"]):
            return Fraction()
        return min(self.remaining_options.values())

    @property
    def held_shares(self) -> Fraction:
        return sum((row.shares for row in self.stock if row.kind in _STOCK_HOLDINGS), Fraction())

    @property
    def open_observations(self) -> tuple[tuple[int, date], ...]:
        observations = {(leg.opening.transaction.account_id, leg.end) for leg in self.open_legs}
        observations.update((row.account, row.through) for row in self.stock
                            if row.kind in _STOCK_HOLDINGS and row.through is not None)
        return tuple(sorted(observations))

    @property
    def accounts(self) -> set[int]:
        return {self.account, *(row.account for row in self.stock),
                *(item.execution.transaction.account_id for item in self.contributions)}


@dataclass(frozen=True)
class Management:
    analysis: Strategies
    store: StrategyDecisions
    openings: dict[BrokerKey, Opening]
    positions: tuple[Position, ...]
    wheel: tuple[Position, ...]
    equity: tuple[StrategyRow, ...]
    candidates: tuple[Candidate, ...]
    review: tuple[ReviewDecision, ...]
    covered_calls: tuple[CoveredCall, ...] = ()
    identity: UnderlyingIdentity = field(default_factory=lambda: UnderlyingIdentity({}), compare=False)

    def holdings(self, *, account: int | None = None, underlying: str | None = None,
                 currency: str | None = None, members: frozenset[tuple[int, str]] | None = None) -> tuple[Holding, ...]:
        confirmed = {item.id for item in self.store.covered_calls if item.disposition == "confirmed"}
        return summarize_holdings(
            (row for position in self.wheel for row in position.stock
             if members is None or (row.account, row.underlying) in members), self.analysis,
            account=account, underlying=underlying, currency=currency,
            covered_calls=(call for call in self.covered_calls if call.decision.id in confirmed),
        )

    def performance(
        self, *, account: int | None = None, underlying: str | None = None, currency: str | None = None,
        start: date | None = None, end: date | None = None, members: frozenset[tuple[int, str]] | None = None,
    ) -> dict[tuple[str, str], Performance]:
        totals = defaultdict(lambda: defaultdict(Cash))
        groups = [(row.kind, row.currency, row.underlying, row.contributions)
                  for row in (*self.positions, *self.wheel)]
        groups.extend(("Equity", row.currency, row.underlying, row.contributions) for row in self.equity)
        for kind, native_currency, instrument, cash in groups:
            if currency and native_currency != currency:
                continue
            for item in cash:
                owner = item.execution.transaction.account_id
                conid = item.underlying or instrument
                if ((account is None or owner == account)
                        and (underlying is None or underlying == conid)
                        and (members is None or (owner, conid) in members)
                        and (start is None or start <= item.day) and (end is None or item.day <= end)):
                    totals[kind, native_currency][item.measure] += item.cash
        return {key: Performance(**values) for key, values in sorted(totals.items())}


def _openings(options: OptionsPnl) -> dict[BrokerKey, Opening]:
    result = {}
    for row in options.events:
        event = row.event
        if (row.kind != "Open" or event is None or row.issue or event.cash is None
                or row.quantity != event.quantity or event.quantity != int(event.quantity)
                or event.contract.multiplier != 100 or nonstandard_deliverable(event.source.attributes)):
            continue
        identity = broker_key(row.transaction)
        attributes = {key: value for key, value in event.source.attributes.items() if key != "rtn"}
        claim = OpeningClaim(identity, _digest((event.source.action_id, attributes)),
                             tuple(sorted({reference_key(source) for source in event.source.occurrences})),
                             0, int(event.quantity))
        result[identity] = Opening(row, claim)
    return result


def _terms(openings: tuple[Opening, ...]) -> tuple[Contract, Contract, str]:
    if not openings:
        raise StrategyDecisionError("Select opening fills for both legs.")
    long = {item.contract for item in openings if item.row.position == "Long"}
    short = {item.contract for item in openings if item.row.position == "Short"}
    accounts = {item.claim.broker_key[:2] for item in openings}
    if len(long) != 1 or len(short) != 1 or len(accounts) != 1:
        raise StrategyDecisionError("Select one long and one short option contract in the same account.")
    bought, = long
    sold, = short
    if (bought.strike == sold.strike or bought.conid == sold.conid
            or replace(bought, conid=sold.conid, strike=sold.strike) != sold):
        raise StrategyDecisionError("Use different strikes with the same underlying, expiry, right and currency.")
    if bought.put_call == "C":
        kind = "Bull call debit" if bought.strike < sold.strike else "Bear call credit"
    else:
        kind = "Bear put debit" if bought.strike > sold.strike else "Bull put credit"
    return bought, sold, kind


def _resolve(decision: StrategyDecision, openings: dict[BrokerKey, Opening]) -> tuple[Opening, ...]:
    selected = []
    totals = defaultdict(int)
    for claim in decision.claims:
        opening = openings.get(claim.broker_key)
        if opening is None or opening.claim.version != claim.version or claim.end > opening.claim.quantity:
            raise StrategyDecisionError("Opening evidence is missing, changed, or unavailable at this date.")
        selected.append(opening)
        totals[opening.row.position] += claim.quantity
    _terms(tuple(selected))
    if totals["Long"] != totals["Short"] or totals["Long"] <= 0:
        raise StrategyDecisionError("Select the same positive number of long and short contracts.")
    return tuple(selected)


def available_quantity(model: Management, identity: BrokerKey, editing: str = "") -> int:
    whole = model.openings[identity].claim
    return whole.quantity - sum(
        claim.quantity for decision in model.store.decisions
        if decision.disposition == "confirmed" and decision.id != editing
        for claim in decision.claims if (claim.broker_key, claim.version) == (identity, whole.version)
    )


def prepare_grouping(model: Management, quantities: dict[BrokerKey, int], editing: str = "") -> StrategyDecision:
    claims = []
    for identity, quantity in sorted(quantities.items()):
        if identity not in model.openings or type(quantity) is not int or quantity <= 0:
            raise StrategyDecisionError("Choose a positive whole contract quantity for each fill.")
        opening = model.openings[identity].claim
        occupied = []
        prior = []
        for decision in model.store.decisions:
            if decision.disposition != "confirmed":
                continue
            for claim in decision.claims:
                if (claim.broker_key, claim.version) == (identity, opening.version):
                    (prior if decision.id == editing else occupied).append((claim.start, claim.end))
        for start, end in sorted(prior):
            if quantity:
                size = min(quantity, end - start)
                claims.append(replace(opening, start=start, quantity=size))
                occupied.append((start, start + size))
                quantity -= size
        before = 0
        for start, end in (*sorted(occupied), (opening.quantity, opening.quantity)):
            if quantity and start > before:
                size = min(quantity, start - before)
                claims.append(replace(opening, start=before, quantity=size))
                quantity -= size
            before = max(before, end)
        if quantity:
            raise StrategyDecisionError("Some of that opening quantity is already allocated.")
    decision = StrategyDecision(editing or uuid4().hex, "confirmed",
                                tuple(sorted(claims, key=lambda item: (item.broker_key, item.start))))
    _resolve(decision, model.openings)
    return decision


def _candidates(options: OptionsPnl, openings: dict[BrokerKey, Opening]) -> tuple[Candidate, ...]:
    times, orders = defaultdict(list), defaultdict(list)
    for row in options.events:
        event = row.event
        if event is None or event.source.attributes.get("transactionType") != "ExchTrade":
            continue
        identity = broker_key(row.transaction)
        scope = (*identity[:2], event.contract.underlying)
        attrs = event.source.attributes
        moment = trade_moment(attrs)
        if moment is not None:
            times[scope, moment].append(identity)
        order = str(attrs.get("ibOrderID") or "").strip()
        reference, placed = attrs.get("orderReference"), attrs.get("orderTime")
        if order.strip("0"):
            orders[scope, row.day, "ID", order].append(identity)
        if reference and str(reference).strip("0 ") and placed and str(placed).strip("0 "):
            orders[scope, row.day, "reference", reference, placed].append(identity)

    candidates = {}
    for clusters, reason in (
        (orders.values(), "Compatible opening fills share broker order evidence."),
        (times.values(), "Compatible opening fills share an exact broker execution timestamp."),
    ):
        for cluster in clusters:
            if len(cluster) < 2 or any(identity not in openings for identity in cluster):
                continue
            selected = tuple(openings[identity] for identity in sorted(cluster))
            claims = tuple(item.claim for item in selected)
            key = _digest(tuple((claim.broker_key, claim.version, claim.quantity) for claim in claims))
            if key in candidates:
                continue
            decision = StrategyDecision(key, "confirmed", claims)
            try:
                _resolve(decision, openings)
            except StrategyDecisionError:
                continue
            candidates[key] = Candidate(decision, _terms(selected)[2], reason)
    return tuple(candidates.values())


def expiry_payoff(bought: Contract, sold: Contract, quantity: int, entry: Decimal) -> Payoff:
    with localcontext(EXECUTION_CONTEXT):
        low, high = sorted((bought.strike, sold.strike))
        width = high - low
        factor = bought.multiplier * quantity

        def value(price: Decimal) -> Decimal:
            def intrinsic(contract: Contract) -> Decimal:
                return max(Decimal(0), price - contract.strike if contract.put_call == "C" else contract.strike - price)
            return entry + factor * (intrinsic(bought) - intrinsic(sold))

        left, right = value(low), value(high)
        root = low + width * -left / (right - left) if (left < 0 < right or right < 0 < left) else None
        plateau = left == 0 or right == 0
        if plateau:
            root = low if left == 0 else high
        prices = {max(Decimal(0), low - width), low, high, high + width}
        if root is not None:
            prices.add(root)
        return Payoff(tuple((price, value(price)) for price in sorted(prices)),
                      max(Decimal(0), left, right), -min(Decimal(0), left, right), root, plateau)


def _owners(analysis: Strategies, decisions: tuple[StrategyDecision, ...]):
    by_opening = defaultdict(list)
    for decision in decisions:
        for claim in decision.claims:
            by_opening[claim.broker_key].append((decision.id, claim))
    starts = defaultdict(Fraction)
    owners = {}
    deliveries = defaultdict(lambda: defaultdict(Fraction))
    order = sorted(range(len(analysis.options)), key=lambda index: (
        analysis.options[index].terminal is None, analysis.options[index].exposure[-1].end,
        broker_key(analysis.options[index].terminal.transaction) if analysis.options[index].terminal else (),
    ))
    for index in order:
        part = analysis.options[index]
        identity = broker_key(part.opening.transaction)
        size = part.exposure[0].contracts
        start = starts[identity]
        starts[identity] += size
        shares = defaultdict(Fraction)
        for key, claim in by_opening[identity]:
            overlap = min(start + size, claim.end) - max(start, claim.start)
            if overlap > 0:
                shares[key] += overlap / size
        if shares and part.terminal and part.terminal.delivery:
            delivery = part.terminal.delivery
            if delivery.source.attributes.get("buySell") == "BUY":
                for key, ratio in shares.items():
                    deliveries[delivery.source.version_id][key] += (
                        ratio * part.exposure[-1].shares / Fraction(delivery.quantity)
                    )
        # Keep a quantity share for each terminal or still-open portion.
        owners[index] = dict(shares)
    return owners, deliveries


def _allocate(item: Contribution, shares: dict):
    before = Fraction()
    for owner, ratio in shares.items():
        end = before + ratio
        yield owner, replace(item, cash=item.cash.share_portion(before, end, Fraction(1)),
                             quantity=item.quantity * ratio)
        before = end
    if before < 1:
        yield None, replace(item, cash=item.cash.share_portion(before, Fraction(1), Fraction(1)),
                            quantity=item.quantity * (1 - before))


def _stock_portion(row: StrategyRow, ratio: Fraction, before: Fraction = Fraction()) -> StrategyRow:
    cost = Cash(row.stock_cost).share_portion(before, before + ratio, Fraction(1)).net
    return replace(row, shares=row.shares * ratio, original_shares=row.original_shares * ratio,
                   stock_cost=cost, contributions=(), effective_entry=None)


def _managed_positions(analysis: Strategies, equity: RealisedPnl, decisions, selected):
    owners, deliveries = _owners(analysis, decisions)
    flow, leg_flow, stock, ungrouped, wheel = (defaultdict(list) for _ in range(5))
    equity_rows = []
    evidence_by_stock = {
        sale.fill.source.version_id: sale for sale in equity.sales if sale.fill is not None
    }
    analysis_rows = list(analysis.rows)
    if deliveries:
        # Existing technical attribution shows put holdings. Include the additional
        # purchased-call acquisitions only when a spread claims their stock.
        for item in _stock_slices(equity, analysis.as_of, include_exercises=True):
            event = item.buy.option_event
            if (item.sell is None and event and event.kind == "Exercise"
                    and item.buy.source.version_id in deliveries):
                analysis_rows.append(replace(_stock_row(item), kind="Exercise-linked holding"))
    available_stock = defaultdict(Fraction)
    expected_stock = defaultdict(Fraction)
    for index, shares in owners.items():
        if shares and (terminal := analysis.options[index].terminal) and terminal.delivery:
            if terminal.delivery.source.attributes.get("buySell") == "BUY":
                for key, ratio in shares.items():
                    expected_stock[key] += analysis.options[index].exposure[-1].shares * ratio
    for row in analysis_rows:
        origin = row.stock_origin.source.version_id if row.stock_origin else None
        shared_stock = deliveries.get(origin, {})
        is_wheel = row.kind in {"Wheel call-away", "Assignment-linked exit", "Assignment-linked holding"}
        stock_used = sum(shared_stock.values(), Fraction())
        before = Fraction()
        for owner, ratio in shared_stock.items():
            detail = _stock_portion(row, ratio, before)
            stock[owner].append(detail)
            available_stock[owner] += detail.original_shares
            before += ratio
        wheel_row = _stock_portion(row, 1 - stock_used, stock_used) if is_wheel and stock_used < 1 else None
        if wheel_row:
            wheel[origin].append(wheel_row)
        remaining_equity = []
        remaining_wheel = []
        for item in row.contributions:
            allocations = owners[item.option_slice] if item.option_slice is not None else shared_stock
            for owner, allocated in _allocate(item, allocations):
                if owner is not None:
                    flow[owner].append(allocated)
                    if item.option_slice is not None and item.measure == "options":
                        leg_flow[owner, item.option_slice].append(allocated.cash)
                    if item.measure == "equity":
                        detail = stock[owner][-1]
                        stock[owner][-1] = replace(detail, contributions=(*detail.contributions, allocated))
                elif item.option_slice is None:
                    (remaining_wheel if wheel_row else remaining_equity).append(allocated)
                else:
                    index = item.option_slice
                    option = analysis.options[index].opening.event
                    if wheel_row and (not stock_used or option.contract.put_call == "P"):
                        remaining_wheel.append(allocated)
                    elif wheel_row:
                        # The wheel receives the part of an unclaimed call that
                        # disposed of its own shares.
                        for target, portion in _allocate(allocated, {origin: 1 - stock_used}):
                            (remaining_wheel if target is not None else ungrouped[option.source.version_id]).append(portion)
                    else:
                        ungrouped[option.source.version_id].append(allocated)
        if wheel_row:
            put_cost = [item for item in remaining_wheel if item.measure == "options" and
                        analysis.options[item.option_slice].opening.event.contract.put_call == "P"]
            effective = row.effective_entry
            if stock_used:
                covered = sum((item.quantity for item in put_cost), Fraction()) * 100
                effective = ((wheel_row.stock_cost - sum((item.cash for item in put_cost), Cash()).net)
                             / fraction_decimal(wheel_row.original_shares)
                             if covered == wheel_row.original_shares else None)
            wheel[origin][-1] = replace(wheel_row, contributions=tuple(remaining_wheel),
                                        effective_entry=effective)
        if remaining_equity:
            equity_rows.append(replace(row, contributions=tuple(remaining_equity)))

    legs = defaultdict(list)
    standalone_entry = defaultdict(list)
    standalone_slices = {row.option_slice for row in analysis.rows if row.option_slice is not None}
    standalone_slices.update(item.option_slice for cash in ungrouped.values() for item in cash)
    lookup, roots = {}, {}
    for index, part in enumerate(analysis.options):
        opened, *terminals = _option_evidence(part)
        last = part.exposure[-1]
        shares = owners[index]
        remaining = 1 - sum(shares.values(), Fraction())
        # Verified assignment-linked quantities already belong to a wheel unless
        # their stock or related option cash has been moved out of that wheel.
        opening_id = opened.source.version_id
        lookup[opening_id] = part.opening
        roots[opening_id] = analysis.option_underlyings[index]
        amounts = dict(shares)
        if remaining and index in standalone_slices:
            unclaimed = sum((item.quantity for item in ungrouped[opening_id]
                             if item.option_slice == index and
                             item.measure == ("options" if part.realised is not None else "premium")), Fraction())
            ratio = unclaimed / last.contracts if part.terminal and unclaimed else remaining
            amounts[opening_id] = ratio
            standalone_entry[opening_id].append(
                part.premium.share_portion(1 - ratio, Fraction(1), Fraction(1)) if part.premium is not None else None
            )
        issue = part.issue
        related = ()
        if len(terminals) == 2 and terminals[1].source.attributes.get("buySell") == "SELL":
            sale = evidence_by_stock.get(terminals[1].source.version_id)
            if sale is not None:
                related = tuple(Execution("FIFO stock acquisition", m.buy.transaction, m.buy.source) for m in sale.matches)
                issue = issue or sale.issue
            else:
                issue = issue or Issue(last.end, "Unresolved stock sale", "No verified equity FIFO sale is available.",
                                       terminals[1].source.occurrences)
        for key, ratio in amounts.items():
            cash = (leg_flow.get((key, index), ()) if isinstance(key, str)
                    else [item.cash for item in ungrouped.get(key, ())
                          if item.option_slice == index and item.measure == "options"])
            legs[key].append(Leg(opened, terminals[0] if terminals else None,
                                 terminals[1] if len(terminals) == 2 else None, last.contract, part.opening.position,
                                 part.exposure[0].contracts * ratio, last.contracts * ratio, last.end.date(),
                                 sum(cash, Cash()) if cash else None, issue, related))

    positions = []
    for decision in decisions:
        key = decision.id
        opening_parts = selected[key]
        bought, sold, kind = _terms(opening_parts)
        first = opening_parts[0].row
        entry = Cash()
        for claim, opening in zip(decision.claims, opening_parts, strict=True):
            entry += opening.row.event.cash.portion(Decimal(claim.start), Decimal(claim.end), opening.row.event.quantity)
        quantity = sum(claim.quantity for claim, opening in zip(decision.claims, opening_parts, strict=True)
                       if opening.row.position == "Long")
        issue = "Some delivered shares lack verified holding or FIFO exit evidence." if available_stock[key] < expected_stock[key] else ""
        underlying = next((analysis.option_underlyings[item.option_slice] for item in flow[key]
                           if item.option_slice is not None), bought.underlying)
        positions.append(_position(key, kind, first, underlying, "Investor-confirmed", flow[key], legs[key],
                                   stock[key], entry, expiry_payoff(bought, sold, quantity, entry.net), issue))

    for opening_id, parts in legs.items():
        if not isinstance(opening_id, int):
            continue
        first = lookup[opening_id]
        kind = "Purchased option" if first.position == "Long" else (
            "Written put" if first.event.contract.put_call == "P" else "Written call")
        opening_cash = standalone_entry[opening_id]
        entry = sum(opening_cash, Cash()) if all(amount is not None for amount in opening_cash) else None
        positions.append(_position(f"opening-{opening_id}", kind, first, roots[opening_id], "Verified lifecycle",
                                   ungrouped[opening_id], parts, (), entry, None))

    wheel_positions = []
    for origin, rows in wheel.items():
        first = rows[0]
        held = any(row.kind == "Assignment-linked holding" for row in rows)
        status = "Incomplete" if any(row.issues for row in rows) else "Open" if held else "Completed"
        wheel_positions.append(Position(
            f"wheel-{origin}", "Wheel", first.instrument, first.underlying, first.stock_origin.transaction.account_id,
            first.currency, first.start, max(row.through for row in rows), status, "Verified delivery and FIFO",
            tuple(item for row in rows for item in row.contributions), stock=tuple(rows),
        ))
    return positions, wheel_positions, tuple(equity_rows)


def _position(key, kind, first, underlying, evidence, cash, legs, stock, entry, payoff, issue="") -> Position:
    opened = min(broker_day(leg.opening.source.attributes["tradeDate"]) for leg in legs)
    held = any(row.kind in _STOCK_HOLDINGS for row in stock)
    incomplete = issue or any(leg.issue for leg in legs) or any(row.issues for row in stock)
    status = "Incomplete" if incomplete else "Open" if held or any(not leg.terminal for leg in legs) else "Completed"
    return Position(
        key, kind, first.event.source.attributes.get("underlyingSymbol") or first.instrument, underlying,
        first.transaction.account_id, first.currency, opened,
        max([leg.end for leg in legs] + [row.through for row in stock]), status, evidence,
        tuple(cash), tuple(legs), tuple(stock), entry, payoff, first.event.contract.expiry, issue,
    )


def project_management(options: OptionsPnl, equity: RealisedPnl, as_of: date, store: StrategyDecisions) -> Management:
    analysis = project_strategies(options, equity, as_of)
    openings = _openings(options)
    selected, review, confirmed = {}, [], []
    for decision in store.decisions:
        if decision.disposition == "rejected":
            review.append(ReviewDecision(decision, "Rejected"))
            continue
        try:
            selected[decision.id] = _resolve(decision, openings)
        except StrategyDecisionError as exc:
            review.append(ReviewDecision(decision, str(exc)))
        else:
            confirmed.append(decision)
    with localcontext(EXECUTION_CONTEXT):
        positions, wheel, equity_rows = _managed_positions(analysis, equity, tuple(confirmed), selected)
        covered_calls = build_covered_calls(
            (row for position in wheel for row in position.stock), analysis, equity, options,
            {claim.broker_key for item in confirmed for claim in item.claims},
        )
    decided = {item.id for item in store.decisions}
    occupied = {(claim.broker_key, claim.version) for item in store.decisions if item.disposition == "confirmed"
                for claim in item.claims}
    available = [candidate for candidate in _candidates(options, openings)
                 if candidate.decision.id not in decided and not any(
                     (claim.broker_key, claim.version) in occupied for claim in candidate.decision.claims)]
    appearances = defaultdict(int)
    for candidate in available:
        for claim in candidate.decision.claims:
            appearances[claim.broker_key] += 1
    candidates = tuple(candidate for candidate in available
                       if all(appearances[claim.broker_key] == 1 for claim in candidate.decision.claims))
    sort_key = lambda row: (row.opened, row.instrument, row.id)
    return Management(analysis, store, openings, tuple(sorted(positions, key=sort_key, reverse=True)),
                      tuple(sorted(wheel, key=sort_key, reverse=True)), equity_rows, candidates, tuple(review),
                      covered_calls, underlying_identity(options, equity))


def load_management(*, as_of: date, ownership_path: Path, history: History) -> Management:
    options, equity = load_performance_replays(as_of=as_of, ownership_path=ownership_path, history=history)
    return project_management(options, equity, as_of, load_strategy_decisions(ownership_path))
