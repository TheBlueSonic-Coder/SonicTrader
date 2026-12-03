"""Evidence-backed historical observations over the economic replays. All amounts are native currency."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal, localcontext
from fractions import Fraction
from functools import cached_property
from pathlib import Path

from engine.broker_activity import broker_day
from engine.dashboard import equity_underlying, option_underlying
from engine.execution import Cash, EXECUTION_CONTEXT, Issue, event_day
from engine.insight_metrics import EntryFill, Filters, InsightReport, Observation, day_band
from engine.market_research import BANDS, MIXED, UNKNOWN, Research, WheelAttribution, classify, load_research
from engine.option_contracts import Contract, nonstandard_deliverable
from engine.statement_coverage import Coverage
from engine.strategies import Contribution, Execution, _option_evidence, project_performance_history, underlying_identity
from engine.strategy_holdings import HoldingLot
from engine.strategy_management import Management, project_management
from engine.strategy_options import capital_timeline, strike_requirement
from repository.sonictax_snapshot import History, broker_key
from repository.strategy_decisions import StrategyDecisions, load_strategy_decisions
from repository.transfer_ownership import load_ownership


OPTION_TYPES = {"Written puts": "Written put", "Written calls": "Written call", "Purchased options": "Purchased option"}
TERMINAL = {"Close": "Voluntary closure", "Expiry": "Expiry", "Exercise": "Exercise", "Assignment": "Assignment"}


def _order(source):
    value = str(source.attributes.get("ibOrderID") or "").strip()
    return value if value.strip("0") else None


def _observation(groups, execution, contract, currency, side, right, underlying, symbol, strategy):
    order = _order(execution.source)
    key = (execution.transaction.account_id, contract, currency, side, order or broker_key(execution.transaction))
    if key not in groups:
        obs = Observation(key, key[0], currency, underlying, symbol, strategy, side, right, identifiable=bool(order))
        if not order:
            obs.issues.add("Missing broker opening-order identity")
        groups[key] = obs
    return groups[key]


def _option_orders(model):
    # Management has already intersected confirmed opening claims with exact FIFO quantity ranges.
    claimed_quantity = defaultdict(Fraction)
    claimed_cash = defaultdict(Cash)
    independent_quantity = defaultdict(Fraction)
    independent_cash = defaultdict(Cash)
    for position in model.positions:
        quantities = independent_quantity if position.payoff is None else claimed_quantity
        amounts = independent_cash if position.payoff is None else claimed_cash
        for leg in position.legs:
            pair = (leg.opening.source.version_id, leg.terminal.source.version_id if leg.terminal else None)
            quantities[pair] += leg.original_quantity
        for item in position.contributions:
            if item.measure == "options":
                amounts[item.option_slice] += item.cash

    confirmed_calls = {decision.id for decision in model.store.covered_calls if decision.disposition == "confirmed"}
    covered = {id(part) for call in model.covered_calls if call.decision.id in confirmed_calls for part in call.parts}
    all_orders, standalone, attributed = {}, {}, {}
    vertical_units = defaultdict(Fraction)
    for index, part in enumerate(model.analysis.options):
        opening, terminal = part.opening, part.terminal
        event = opening.event
        evidence = _option_evidence(part)
        first = evidence[0]
        original = part.exposure[0].contracts
        # original_quantity in the strategy model uses the same first exposure interval.
        pair = (first.source.version_id, terminal.event.source.version_id if terminal else None)
        claimed = claimed_quantity[pair]
        independent = independent_quantity[pair] if id(part) not in covered else Fraction()
        for groups, skip in ((all_orders, Fraction()), (standalone, claimed), (attributed, original - independent)):
            qty = original - skip
            if qty <= 0:
                continue
            contract = event.contract
            right = "Put" if contract.put_call == "P" else "Call"
            kind = ("Written put" if right == "Put" else "Written call") if part.is_short else "Purchased option"
            row = _observation(groups, first, contract.conid, contract.currency, opening.position, right,
                               model.analysis.option_underlyings[index], event.source.attributes.get("underlyingSymbol")
                               or contract.underlying, kind)
            if groups is all_orders and claimed:
                vertical_units[row.key] += claimed
            premium = part.premium.share_portion(skip, original, original) if part.premium is not None else None
            standard = (kind == "Written put" and contract.multiplier == 100
                        and not nonstandard_deliverable(first.source.attributes))
            capital = strike_requirement(contract, qty) if standard else None
            row.entries.append(EntryFill(first, opening.day, qty, contract.expiry, premium, capital))
            if standard and not part.interval_uncertain:
                intervals = [replace(e, contracts=e.contracts * qty / original) for e in part.exposure]
                row.capital_days = (row.capital_days or Decimal()) + capital_timeline(intervals).capital_days
            row.evidence.extend(evidence)
            row.through = max(row.through or date.min, part.exposure[-1].end.date())
            if part.issue:
                row.issues.add(part.issue.reason)
                row.references.extend(part.issue.sources)
            if terminal is None:
                row.remaining += qty
                continue
            row.terminals[TERMINAL[terminal.kind]] += qty
            if terminal.delivery:
                row.delivery_ids.add(terminal.delivery.source.version_id)
            if part.realised is None:
                row.issues.add("Terminal cash unavailable")
                continue
            cash = part.realised
            if groups is attributed:
                cash = independent_cash[index]
            elif skip:
                owned = claimed_cash[index]
                cash = Cash(cash.gross - owned.gross, cash.commission - owned.commission, cash.taxes - owned.taxes)
            row.flows.append(Contribution("options", evidence[1], terminal.day, cash, qty, "original contracts",
                                          row.underlying, index))
            row.allocations.append(f"{first.transaction.broker_id} → {evidence[1].transaction.broker_id} · "
                                   f"{qty} original contracts · {cash.net} {row.currency}")
    for key, claimed in vertical_units.items():
        row = all_orders[key]
        total = sum((e.quantity for e in row.entries), Fraction())
        row.strategy = "Confirmed vertical leg" if claimed == total else "Partly attributed to vertical"
        row.entries = [replace(e, capital=None) for e in row.entries]
        row.capital_days = None
    return tuple(all_orders.values()), tuple(standalone.values()), tuple(attributed.values())


def _equities(equity, identity, as_of, managed=()):
    # Strategy stock rows retain FIFO acquisition lineage, including splits and transfers.
    removed = defaultdict(Fraction)
    assigned_cash = defaultdict(Cash)
    assigned_quantity = defaultdict(Fraction)
    for position in managed:
        for stock in position.stocks:
            origin = stock.stock_origin.source.version_id
            removed[origin] += stock.original_shares
            for item in stock.contributions:
                if item.measure == "equity":
                    pair = (origin, item.execution.source.version_id)
                    assigned_cash[pair] += item.cash
                    assigned_quantity[pair] += item.quantity
    groups, origins = {}, {}
    for fill in equity.history.openings:
        qty = abs(Fraction(fill.quantity)) - removed[fill.source.version_id]
        if qty <= 0:
            continue
        side = "Short" if fill.is_short else "Long"
        opening = Execution("Equity opening", fill.transaction, fill.source)
        row = _observation(groups, opening, fill.conid, fill.currency, side, "", identity(fill.transaction.account_id,
                           fill.conid), fill.source.attributes.get("symbol") or fill.conid, side + " equity")
        row.entries.append(EntryFill(opening, fill.moment.date(), qty))
        row.evidence.append(opening)
        if fill.option_event:
            row.delivery_ids.add(fill.source.version_id)
        row.remaining += qty
        origins[fill.source.version_id] = row
    for sale in equity.sales:
        if sale.cash is None:
            continue
        exit_fill = Execution("Equity close", sale.transaction, sale.fill.source)
        for match in sale.matches:
            origin = match.buy.source.version_id
            pair = (origin, sale.fill.source.version_id)
            qty = Fraction(match.quantity) - assigned_quantity[pair]
            if not qty or origin not in origins:
                continue
            row = origins[origin]
            row.remaining -= qty * match.origin_per_share
            row.through = max(row.through or date.min, sale.day)
            row.evidence.append(exit_fill)
            if sale.fill.option_event:
                row.delivery_ids.add(exit_fill.source.version_id)
            row.references.extend(ref for movement in match.movements for ref in movement.sources)
            row.terminals["Assignment" if sale.fill.option_event else "Voluntary closure"] += qty
            cash = match.buy_cash + match.sale_cash
            if pair in assigned_cash:
                used = assigned_cash[pair]
                cash = Cash(cash.gross - used.gross, cash.commission - used.commission, cash.taxes - used.taxes)
            row.flows.append(Contribution("equity", exit_fill, sale.day, cash, qty, "shares",
                                          identity(sale.transaction.account_id, sale.fill.conid)))
            row.allocations.append(f"{match.buy.transaction.broker_id} → {sale.transaction.broker_id} · "
                                   f"{qty} shares · {cash.net} {row.currency}")
    for row in groups.values():
        if row.remaining:
            row.through = equity.coverage[row.account].through
            issue = equity.history.issue_at((row.account, row.key[1]), datetime.combine(as_of, time.max))
            if issue:
                row.issues.add(issue.reason)
                row.references.extend(issue.sources)
    return tuple(groups.values())


def _strategies(model):
    groups = {}
    origins = {}
    positions = (*model.wheel, *(p for p in model.positions if p.payoff is not None))
    traced_shares = defaultdict(Fraction)
    for position in positions:
        for stock in position.stock:
            traced_shares[stock.stock_origin.source.version_id] += stock.original_shares
    for pos in positions:
        wheel = pos.kind == "Wheel"
        if wheel:
            fill = pos.stock[0].stock_origin
            attrs = fill.source.attributes
            delivery = _order(fill.source) or attrs.get("positionActionID") or broker_key(fill.transaction)
            put_contracts = tuple(sorted({e.source.attributes.get("conid", "") for stock in pos.stock
                                          for e in stock.executions if e.label == "Option assignment"
                                          and e.source.attributes.get("putCall") == "P"}))
            key = ("wheel", pos.account, pos.underlying, pos.currency, pos.opened, put_contracts, delivery)
        else:
            key = ("vertical", pos.id)
        if key not in groups:
            right = "Put" if wheel or pos.legs[0].contract.put_call == "P" else "Call"
            groups[key] = Observation(key, pos.account, pos.currency, pos.underlying, pos.instrument, pos.kind,
                                      "Short" if wheel else "Mixed", right)
        row = groups[key]
        row.through = max(row.through or date.min, pos.through)
        if pos.status == "Open":
            row.remaining += pos.held_shares or sum((leg.quantity for leg in pos.open_legs), Fraction())
        if pos.status == "Incomplete":
            row.issues.add(pos.issue or "Incomplete strategy evidence")
        row.flows.extend(item for item in pos.contributions if item.measure in ("equity", "options"))
        row.stocks.extend(pos.stock)
        for stock in pos.stock:
            row.evidence.extend(stock.executions)
            row.references.extend(stock.references)
            row.issues.update(issue.reason for issue in stock.issues)
            if wheel and stock.kind == "Wheel call-away":
                row.delivery_ids.update(e.source.version_id for e in stock.executions if e.label == "Stock disposal")
        if wheel:
            origins[fill.source.version_id] = row
            row.delivery_ids.add(fill.source.version_id)
            if traced_shares[fill.source.version_id] != abs(Fraction(fill.source.attributes["quantity"])):
                row.issues.add("The verified stock lineage covers only part of the assignment delivery")
            for item in pos.contributions:
                if item.measure == "premium" and item.execution.source.attributes.get("putCall") == "P":
                    expiry = broker_day(item.execution.source.attributes.get("expiry"))
                    row.entries.append(EntryFill(item.execution, item.day, item.quantity, expiry, item.cash))
            if not row.entries:
                row.entries.append(EntryFill(fill, pos.opened, Fraction()))
            row.terminals.update(stock.kind for stock in pos.stock if stock.kind != "Assignment-linked holding")
        else:
            row.confirmations.add(pos.id)
            for leg in pos.legs:
                attrs = leg.opening.source.attributes
                row.entries.append(EntryFill(leg.opening, broker_day(attrs["tradeDate"]), leg.original_quantity,
                                             broker_day(attrs["expiry"])))
                row.evidence.extend(e for e in (leg.opening, leg.terminal, leg.delivery, *leg.related) if e)
                if leg.terminal:
                    row.terminals[TERMINAL.get(leg.terminal.label.split()[-1].capitalize(), leg.terminal.label)] += leg.quantity
                if leg.issue:
                    row.issues.add(leg.issue.reason)

    confirmed = {decision.id for decision in model.store.covered_calls if decision.disposition == "confirmed"}
    for call in model.covered_calls:
        if call.decision.id not in confirmed:
            continue
        evidence = [e for part in call.parts for e in _option_evidence(part)]
        for stock, cash in call.allocations:
            row = origins[stock.stock_origin.source.version_id]
            row.confirmations.add(call.decision.id)
            row.evidence.extend(evidence)
            # The confirmed batch has one closing timestamp. Its allocation is authoritative at batch level.
            row.flows.append(Contribution("confirmed covered call", evidence[1], call.decision.closed, cash,
                                          stock.original_shares, "original shares", row.underlying))
    return tuple(groups.values())


@dataclass(frozen=True)
class EntryFacts:
    """Executed fill facts. Source keys address evidence without exposing later outcomes as features."""
    broker_identity: tuple
    source_version: int
    account: int
    order: str | None
    moment: datetime
    currency: str
    instrument: str
    underlying: str
    side: str
    quantity: Decimal
    price: Decimal
    net_opening_cash: Decimal
    contract: Contract | None

    @property
    def dte(self) -> int | None:
        return (self.contract.expiry - self.moment.date()).days if self.contract else None


def _entry_facts(options, equity):
    entries = []
    for row in options.events:
        event = row.event
        if row.kind != "Open" or row.quantity is None or event is None or event.cash is None:
            continue
        contract = event.contract
        entries.append(EntryFacts(broker_key(row.transaction), event.source.version_id, row.transaction.account_id,
                                  _order(event.source), event.moment,
                                  contract.currency, contract.conid, contract.underlying, row.position,
                                  event.quantity, Decimal(event.source.attributes["tradePrice"]),
                                  event.cash.net, contract))
    for fill in equity.history.openings:
        entries.append(EntryFacts(broker_key(fill.transaction), fill.source.version_id, fill.transaction.account_id,
                                  _order(fill.source), fill.moment,
                                  fill.currency, fill.conid, fill.conid, "Short" if fill.is_short else "Long",
                                  abs(fill.quantity), fill.price, fill.cash.net, None))
    return tuple(sorted(entries, key=lambda e: (e.moment, e.broker_identity)))


@dataclass(frozen=True)
class Diagnostic:
    account: int
    currency: str
    day: date | None
    issue: Issue
    book: str
    underlying: str
    side: str
    right: str


@dataclass
class Insights:
    as_of: date
    accounts: dict
    coverage: dict
    options: tuple
    standalone: tuple
    equities: tuple
    strategies: tuple
    management: Management
    diagnostics: tuple
    attributed: tuple
    source: "InsightSource"
    entry_fills: tuple[EntryFacts, ...]

    def linked_wheels(self, rows):
        # One call-away can sell stock from multiple assignments. A selected wheel still denotes its own lineage.
        wheels = {row.key for row in rows if row.strategy == "Wheel"}
        deliveries = {key for row in rows if row.strategy != "Wheel" for key in row.delivery_ids}
        return tuple(r for r in self.strategies if r.strategy == "Wheel"
                     and (r.key in wheels or deliveries.intersection(r.delivery_ids)))

    def wheel_details(self, row):
        """Components sum to the wheel lifetime cash, including the explicit confirmation bridge."""
        components = defaultdict(Cash)
        for flow in row.flows:
            if flow.measure == "options":
                component = ("Realised put premium" if flow.execution.source.attributes.get("putCall") == "P"
                             else "Call-away option P&L")
            else:
                component = "Realised equity P&L" if flow.measure == "equity" else "Confirmed covered-call P&L"
            components[component] += flow.cash
        return components, tuple(lot for lot in self.holding_lots if lot.row.stock_origin.source.version_id in row.delivery_ids)

    @cached_property
    def holding_lots(self) -> tuple[HoldingLot, ...]:
        return tuple(lot for holding in self.management.holdings() for lot in holding.lots)

    @cached_property
    def market_contexts(self):
        return {row.key: classify(row, self.source.research) for row in self.options
                if row.side == "Short" and row.right == "Put"}

    @cached_property
    def wheel_attributions(self):
        by_fill = {entry.execution.source.version_id: row for row in self.options
                   if row.key in self.market_contexts for entry in row.entries}
        result = {}
        for wheel in self.strategies:
            if wheel.strategy != "Wheel":
                continue
            deliveries = {stock.stock_origin.source.version_id for stock in wheel.stocks}
            origins = {}
            missing_origin = False
            for stock in wheel.stocks:
                # Management has already removed any part claimed by a confirmed vertical.
                parts = {item.option_slice for item in stock.contributions if item.option_slice is not None}
                evidenced = False
                for index in parts:
                    part = self.management.analysis.options[index]
                    if not (part.is_short and part.opening.event.contract.put_call == "P"
                            and part.terminal and part.terminal.kind == "Assignment"):
                        continue
                    row = by_fill.get(part.opening.event.source.version_id)
                    if row is None:
                        missing_origin = True
                    else:
                        evidenced = True
                        origins[row.key] = row
                if not evidenced or any(i.status == "Unresolved put premium attribution" for i in stock.issues):
                    missing_origin = True
            bands = {self.market_contexts[key].band for key in origins}
            if missing_origin or not bands or "Unavailable" in bands:
                band = UNKNOWN
            else:
                band = MIXED if len(bands) > 1 else next(iter(bands))
            lots = tuple(lot for lot in self.holding_lots if lot.row.stock_origin.source.version_id in deliveries)
            result[wheel.key] = WheelAttribution(wheel, band, tuple(origins.values()), lots)
        return result

    def market_linked_wheels(self, orders):
        keys = {row.key for row in orders}
        candidates = (self.wheel_attributions[w.key] for w in self.linked_wheels(orders))
        # Several put orders can deliver to the same lot and a vertical can own part of it.
        # A shared delivery alone cannot assign that wheel to a fully claimed origin.
        return tuple(ctx for ctx in candidates if any(origin.key in keys for origin in ctx.origins)
                     or (ctx.band == UNKNOWN and not ctx.origins))

    def report(self, filters: Filters):
        if filters.period.end and filters.period.end < self.as_of:
            return self.source.project(filters.period.end).report(filters)
        scope = filters.scope
        if scope == "All option orders":
            source = self.options
        elif scope == "Equities":
            source = self.equities
        elif scope in OPTION_TYPES:
            source = (r for r in self.standalone if r.strategy == OPTION_TYPES[scope])
        elif scope == "Wheels and verticals":
            source = self.strategies
        elif scope == "All strategies":
            source = self.attributed
        else:
            source = (r for r in self.strategies if r.strategy == scope)
        f = filters
        research_scope = scope == "Written puts"
        band = f.market_band if research_scope else None
        if band is not None and band not in BANDS:
            raise ValueError("Unknown Market Safety band.")
        blocked = bool(band and not self.source.research.archive)
        eligible = matched = 0
        rows, completed = [], []
        ledger = {k: [] for k in ("Booked in period", "Outside completed cohort", "Uncountable cash",
                                   "Earlier cash of completed trades", "Completed lifetime cash")}
        for row in source:
            if (row.currency != f.currency or (f.right and row.right != f.right) or (f.side and row.side != f.side)
                    or (f.dte and day_band(row.dte) != f.dte) or (f.outcome and row.outcome != f.outcome)):
                continue
            flows = [c for c in row.flows if (f.account is None or c.execution.transaction.account_id == f.account)
                     and (not f.underlying or (c.underlying or row.underlying) == f.underlying)]
            origin = (f.account is None or row.account == f.account) and (not f.underlying or row.underlying == f.underlying)
            if not origin and not flows:
                continue
            if (f.period.end and row.opened > f.period.end or
                    row.status == "Completed" and f.period.start and row.through < f.period.start):
                continue
            whole = origin and len(flows) == len(row.flows)
            inside = whole and row.status == "Completed" and f.period.contains(row.through)
            if research_scope:
                context = self.market_contexts[row.key]
                if inside:
                    eligible += 1
                    matched += context.band != "Unavailable"
                if blocked or (band and context.band != band):
                    continue
            rows.append(row)
            if inside:
                completed.append(row)
            for c in flows:
                pair = (row, c)
                if inside:
                    ledger["Completed lifetime cash"].append(pair)
                if f.period.contains(c.day):
                    ledger["Booked in period"].append(pair)
                    if not inside:
                        ledger["Outside completed cohort" if row.identifiable else "Uncountable cash"].append(pair)
                elif inside and f.period.start and c.day < f.period.start:
                    ledger["Earlier cash of completed trades"].append(pair)
        coverage = {k: self.coverage.get(k, Coverage(None, None)) for k in self.accounts
                    if f.account is None or k == f.account}
        book = "Equity" if scope == "Equities" else "Option" if scope in (*OPTION_TYPES, "All option orders") else ""
        side = f.side or {"Written puts": "Short", "Written calls": "Short", "Purchased options": "Long"}.get(scope)
        right = f.right or {"Written puts": "Put", "Written calls": "Call"}.get(scope)
        issues = tuple(d for d in self.diagnostics if d.account in coverage and
                       all(not wanted or not actual or wanted == actual for wanted, actual in (
                           (f.currency, d.currency), (f.underlying, d.underlying), (book, d.book),
                           (side, d.side), (right, d.right))) and
                       (d.day is None or f.period.end is None or d.day <= f.period.end))
        linked = self.linked_wheels(rows)
        attributed = self.market_linked_wheels(completed) if research_scope else ()
        return InsightReport(f, tuple(rows), tuple(completed), ledger, coverage, issues, self.as_of, linked,
                             self.market_contexts if research_scope else {}, eligible, matched, attributed,
                             self.source.research.status, blocked)


@dataclass(frozen=True)
class InsightSource:
    history: History
    ownership: dict
    decisions: StrategyDecisions
    research: Research = Research()

    def project(self, as_of: date):
        return _project(self, as_of)


def load_insights(*, history: History, ownership_path: Path, as_of: date | None = None):
    source = InsightSource(history, load_ownership(ownership_path), load_strategy_decisions(ownership_path),
                           load_research(ownership_path))
    return source.project(as_of or date.today())


def _project(source: InsightSource, as_of: date):
    # Bound the broker event stream before delivery linkage and retrospective decisions are resolved.
    transactions, statements = source.history
    history = (tuple(tx for tx in transactions if any((event_day(tx.kind, v.attributes) or date.min) <= as_of
                                                       for v in tx.versions)), statements)
    options, equity = project_performance_history(*history, source.ownership, as_of)
    model = project_management(options, equity, as_of, source.decisions)
    with localcontext(EXECUTION_CONTEXT):
        orders, standalone, independent = _option_orders(model)
        identity = underlying_identity(options, equity)
        equities = _equities(equity, identity, as_of)
        strategies = _strategies(model)
        independent_equity = _equities(equity, identity, as_of, strategies)
        attributed = (*independent, *independent_equity, *strategies)
    issues = [Diagnostic(r.transaction.account_id, r.currency, r.day, r.issue, "Option",
                         identity(r.transaction.account_id, option_underlying(r)), r.position,
                         {"P": "Put", "C": "Call"}.get(r.event.contract.put_call, "") if r.event else "")
              for r in options.events if r.issue and (r.day is None or r.day <= as_of)]
    issues.extend(Diagnostic(r.transaction.account_id, r.currency, r.day, r.issue, "Equity",
                             identity(r.transaction.account_id, equity_underlying(r)),
                             ("Short" if r.fill.is_short else "Long") if r.fill else "", "")
                  for r in equity.sales if r.issue and (r.day is None or r.day <= as_of))
    # A reconciled sibling fill cannot establish completion when another opening on that order was rejected.
    accepted = {e.execution.source.version_id for row in (*orders, *equities) for e in row.entries}
    ambiguous = set()
    brokerage_ids = defaultdict(set)
    for tx in history[0]:
        for v in tx.versions:
            a = v.attributes
            if a.get("openCloseIndicator") != "O" or a.get("assetCategory") not in ("OPT", "STK") or not _order(v):
                continue
            key = (tx.account_id, str(a.get("conid")), a.get("currency"), a.get("buySell"), _order(v))
            if all(w.version_id not in accepted for w in tx.versions):
                ambiguous.add(key)
            if a.get("brokerageOrderID") not in (None, "", "0"):
                brokerage_ids[key].add(a["brokerageOrderID"])
    for row in (*orders, *standalone, *equities, *independent, *independent_equity):
        account, conid, currency, side, oid = row.key
        key = (account, conid, currency, "BUY" if side == "Long" else "SELL", oid)
        if key in ambiguous:
            row.identifiable = False
            row.issues.add("Opening order includes unresolved fill evidence")
        if len(brokerage_ids[key]) > 1:
            row.identifiable = False
            row.issues.add("The IB order ID has conflicting brokerage order identities")
    return Insights(as_of, model.analysis.accounts, equity.coverage | options.coverage, orders, standalone, equities,
                    strategies, model, tuple(issues), attributed, source, _entry_facts(options, equity))

