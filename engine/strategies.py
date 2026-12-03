"""Read-only, quantity-conserving strategy attribution over existing replays."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path

from engine.execution import EXECUTION_CONTEXT, Cash, Issue, broker_conid, fraction_decimal
from engine.options_pnl import OptionRow, OptionsPnl, replay_options_pnl
from engine.realised_pnl import Fill, RealisedPnl, replay_realised_pnl
from engine.strategy_options import OptionSlice, call_cover, capital_timeline, option_slices, roll_candidates
from repository.sonictax_snapshot import (
    History, SNAPSHOT_PATH, USER_DATABASE_PATH, BrokerTransaction, Occurrence, SourceVersion, StatementRef, read_history,
)
from repository.transfer_ownership import load_ownership


@dataclass(frozen=True)
class Execution:
    label: str
    transaction: BrokerTransaction
    source: SourceVersion


@dataclass(frozen=True)
class Contribution:
    measure: str
    execution: Execution
    day: date
    cash: Cash
    quantity: Fraction
    unit: str
    underlying: str | None = None
    option_slice: int | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class StrategyRow:
    kind: str
    status: str
    evidence: str
    account: int
    underlying: str
    currency: str
    instrument: str
    start: date | None
    through: date | None
    shares: Fraction | None = None
    original_shares: Fraction | None = None
    stock_cost: Decimal | None = None
    effective_entry: Decimal | None = None
    contributions: tuple[Contribution, ...] = ()
    executions: tuple[Execution, ...] = ()
    references: tuple[Occurrence | StatementRef, ...] = ()
    issues: tuple[Issue, ...] = ()
    detail: str = ""
    option_slice: int | None = field(default=None, compare=False, repr=False)
    stock_origin: Execution | None = field(default=None, compare=False, repr=False)

    @property
    def accounts(self) -> set[int]:
        return {self.account, *(execution.transaction.account_id for execution in self.executions)}

    @property
    def holding_days(self) -> int | None:
        return (self.through - self.start).days if self.start and self.through else None


@dataclass(frozen=True)
class Performance:
    premium: Cash = Cash()
    options: Cash = Cash()
    equity: Cash = Cash()

    @property
    def combined(self) -> Cash:
        return self.options + self.equity


@dataclass(frozen=True)
class Capital:
    peak: Decimal
    capital_days: Decimal
    at_verified_cutoff: Decimal
    uncertain: bool


@dataclass(frozen=True)
class Strategies:
    as_of: date
    accounts: dict[int, str]
    rows: tuple[StrategyRow, ...]
    options: tuple[OptionSlice, ...]
    coverage: dict[int, date | None]
    call_candidates: dict[int, tuple[Execution, ...]]
    option_underlyings: tuple[str, ...]

    @staticmethod
    def performance(
        rows: tuple[StrategyRow, ...], account: int | None = None, *,
        currency: str | None = None, start: date | None = None, end: date | None = None,
        underlying: str | None = None, members: frozenset[tuple[int, str]] | None = None,
    ) -> dict[tuple[str, str], Performance]:
        if start and end and start > end:
            raise ValueError("From date must be on or before To date.")
        totals = defaultdict(lambda: defaultdict(Cash))
        for row in rows:
            if currency is not None and row.currency != currency:
                continue
            for part in row.contributions:
                conid = part.underlying or row.underlying
                owner = part.execution.transaction.account_id
                if ((account is None or owner == account)
                        and (start is None or part.day >= start) and (end is None or part.day <= end)
                        and (underlying is None or conid == underlying)
                        and (members is None or (owner, conid) in members)):
                    bucket = totals[conid, row.currency]
                    bucket[part.measure] += part.cash
        return {key: Performance(**amounts) for key, amounts in sorted(totals.items())}

    def secured_capital(self, account: int | None = None, *,
                        members: frozenset[tuple[int, str]] | None = None) -> dict[tuple[int, str], Capital]:
        intervals = defaultdict(list)
        active = defaultdict(Decimal)
        uncertain = set()
        with localcontext(EXECUTION_CONTEXT):
            for index, part in enumerate(self.options):
                if not part.is_short or part.opening.event.contract.put_call != "P":
                    continue
                if account is not None and part.account != account:
                    continue
                if members is not None and (part.account, self.option_underlyings[index]) not in members:
                    continue
                key = part.account, part.opening.currency
                intervals[key].extend(part.exposure)
                if part.terminal is None:
                    if part.interval_uncertain:
                        uncertain.add(key)
                    else:
                        active[key] += part.exposure[-1].secured_capital
            for row in self.rows:
                if row.kind == "Written put" and row.evidence == "Unresolved evidence":
                    if (account is None or row.account == account) and (members is None or (row.account, row.underlying) in members):
                        uncertain.add((row.account, row.currency))
            results = {}
            for key in sorted(intervals.keys() | uncertain):
                history = capital_timeline(intervals[key])
                results[key] = Capital(history.peak, history.capital_days, active[key], key in uncertain)
        return results


@dataclass
class _Shares:
    buy: Fill
    account: int
    conid: str
    quantity: Fraction
    origin_quantity: Fraction
    buy_cash: Cash
    through: date
    sell: Fill | None = None
    sale_cash: Cash | None = None
    references: tuple[Occurrence | StatementRef, ...] = ()
    issues: list[Issue] = field(default_factory=list)
    contributions: list[Contribution] = field(default_factory=list)
    executions: list[Execution] = field(default_factory=list)
    put_cash: Cash | None = None
    put_attributed: Fraction = Fraction(0)
    put_realised_quantity: Fraction = Fraction(0)

    @property
    def put(self):
        event = self.buy.option_event
        return event if event and event.kind == "Assignment" and event.contract.put_call == "P" else None

    @property
    def call(self):
        event = self.sell.option_event if self.sell else None
        return event if event and event.kind == "Assignment" and event.contract.put_call == "C" else None


def _stock_slices(equity: RealisedPnl, as_of: date, *, include_exercises: bool = False) -> list[_Shares]:
    slices = []
    possible_exits = {}
    for sale in reversed(equity.sales):
        if sale.fill and sale.fill.is_short:
            continue
        if sale.issue and sale.fill:
            possible_exits.setdefault((sale.fill.transaction.account_id, sale.fill.conid), sale.issue)
        if sale.cash is None:
            continue
        for match in sale.matches:
            quantity = Fraction(match.quantity)
            slices.append(_Shares(
                match.buy, sale.fill.transaction.account_id, sale.fill.conid, quantity, quantity * match.origin_per_share,
                match.buy_cash, sale.day, sale.fill, match.sale_cash,
                tuple(source for movement in match.movements for source in movement.sources),
            ))
    for key, checkpoints in sorted(equity.history.checkpoints.items()):
        account, conid = key
        through = equity.coverage[account].through
        if through is None:
            continue
        blocker = equity.history.issue_at(key, datetime.combine(as_of, time.max)) or possible_exits.get(key)
        for lot in checkpoints[-1][1]:
            event = lot.fill.option_event
            if event is None or (event.contract.put_call != "P" and not include_exercises):
                continue
            remaining = lot.take(lot.remaining)
            end = min(through, blocker.moment.date()) if blocker else through
            slices.append(_Shares(
                lot.fill, account, conid, lot.remaining, lot.remaining * lot.origin_per_share, remaining.cash,
                end, references=tuple(source for movement in lot.movements for source in movement.sources),
                issues=[blocker] if blocker else [],
            ))
    return slices


def _option_evidence(part: OptionSlice) -> tuple[Execution, ...]:
    event = part.opening.event
    executions = [Execution("Option opening", event.transaction, event.source)]
    if part.terminal:
        end = part.terminal.event
        executions.append(Execution(f"Option {part.terminal.kind.lower()}", end.transaction, end.source))
        if delivery := part.terminal.delivery:
            executions.append(Execution("Stock delivery", delivery.transaction, delivery.source))
    return tuple(executions)


def _option_cash(part: OptionSlice, evidence, start: Fraction, end: Fraction, total: Fraction, index: int):
    contributions = []
    proportion = (end - start) / total
    if part.is_short and part.premium is not None:
        amount = part.premium.share_portion(start, end, total)
        contributions.append(Contribution(
            "premium", evidence[0], part.opening.day, amount, part.exposure[0].contracts * proportion, "contracts",
            option_slice=index,
        ))
    if part.realised is not None:
        amount = part.realised.share_portion(start, end, total)
        contributions.append(Contribution(
            "options", evidence[1], part.terminal.day, amount, part.exposure[-1].contracts * proportion, "contracts",
            option_slice=index,
        ))
    return contributions


def _assign_cash(parts: tuple[OptionSlice, ...], shares: list[_Shares], cover):
    targets = defaultdict(list)
    for stock in shares:
        if stock.put:
            targets[stock.put.source.version_id].append(stock)
        if stock.call:
            targets[stock.call.source.version_id].append(stock)
    rows = []
    portions = sorted(enumerate(parts), key=lambda pair: (
        pair[1].opening.event.moment, pair[1].opening.transaction.broker_id,
    ))
    for index, part in portions:
        is_put = part.opening.event.contract.put_call == "P"
        terminal = part.terminal
        assigned = part.is_short and terminal is not None and terminal.kind == "Assignment"
        evidence = _option_evidence(part)
        period = part.exposure[-1]
        size = period.shares
        allocated = Fraction(0)
        cover_evidence = cover.get(index, ())
        if assigned and terminal.delivery:
            # The stock fill does not distinguish which opening contract produced each share.
            # Spread each contributing opening over every disposition and remainder of that fill.
            ratio = size / Fraction(terminal.delivery.quantity)
            for stock in targets.get(terminal.event.source.version_id, ()):
                quantity = stock.origin_quantity if is_put else stock.quantity
                end = allocated + quantity * ratio
                if end > size:
                    raise ValueError("Stock attribution exceeds the verified option delivery quantity.")
                amounts = _option_cash(part, evidence, allocated, end, size, index)
                stock.contributions.extend(amounts)
                stock.executions.extend(evidence + cover_evidence)
                if part.issue and part.issue not in stock.issues:
                    stock.issues.append(part.issue)
                if is_put:
                    stock.put_attributed += end - allocated
                    if part.realised is not None:
                        stock.put_cash = (stock.put_cash or Cash()) + amounts[-1].cash
                        stock.put_realised_quantity += end - allocated
                allocated = end
        if allocated == size:
            continue
        kind = ("Written put" if is_put else "Written call") if part.is_short else "Purchased option"
        issues = [part.issue] if part.issue else []
        if assigned and not issues:
            detail = "Verified option delivery has insufficient reconciled stock lot evidence for this quantity."
            issues.append(Issue(terminal.event.moment, "Unresolved stock attribution", detail,
                                terminal.delivery.source.occurrences if terminal.delivery else ()))
        association = "Verified lifecycle · Inferred coverage" if cover_evidence and not assigned else "Verified lifecycle"
        description = terminal.kind if terminal else "Open at the last verified observation"
        if cover_evidence:
            description += " · Possible continuous share coverage"
        rows.append(StrategyRow(
            kind, "Incomplete" if issues else "Closed" if terminal else "Ongoing", association,
            part.account, period.contract.underlying, period.contract.currency,
            part.opening.event.source.attributes.get("underlyingSymbol") or period.contract.underlying,
            part.opening.day, period.end.date(), size - allocated,
            contributions=tuple(_option_cash(part, evidence, allocated, size, size, index)),
            executions=evidence + cover_evidence, issues=tuple(issues), detail=description, option_slice=index,
        ))
    return rows


def _stock_row(stock: _Shares) -> StrategyRow:
    buy = Execution("Stock acquisition", stock.buy.transaction, stock.buy.source)
    sell = stock.sell
    evidence = [buy]
    if sell:
        exit_execution = Execution("Stock disposal", sell.transaction, sell.source)
        evidence.append(exit_execution)
        stock.contributions.append(Contribution(
            "equity", exit_execution, sell.moment.date(), stock.buy_cash + stock.sale_cash, stock.quantity, "shares",
        ))
    kind = "Equity sale"
    if stock.put:
        kind = "Wheel call-away" if stock.call else "Assignment-linked exit" if sell else "Assignment-linked holding"
    elif stock.call:
        kind = "Call-away"
    if stock.put and stock.put_attributed != stock.origin_quantity:
        stock.issues.append(Issue(stock.buy.moment, "Unresolved put premium attribution",
                                  "Matched put evidence does not cover the stock slice.", stock.buy.source.occurrences))
    cost = stock.buy_cash.net.copy_negate()
    entry = None
    if stock.put_cash is not None and stock.put_realised_quantity == stock.origin_quantity:
        entry = (cost - stock.put_cash.net) / fraction_decimal(stock.origin_quantity)
    detail = ""
    if stock.call:
        detail = ("Possible continuous share coverage · see the covering lots"
                  if any(item.label == "Potential covering lot" for item in stock.executions)
                  else "Continuous share coverage from the call opening is unverified.")
    return StrategyRow(
        kind, "Incomplete" if stock.issues else "Completed" if stock.put and stock.call else "Closed" if sell else "Ongoing",
        "Verified delivery and FIFO" if stock.put or stock.call else "Verified FIFO",
        stock.account, stock.conid, stock.buy.currency,
        (sell or stock.buy).source.attributes.get("symbol") or stock.conid,
        stock.buy.moment.date(), stock.through, stock.quantity, stock.origin_quantity, cost, entry,
        tuple(stock.contributions), _unique_executions((*evidence, *stock.executions)),
        stock.references + stock.buy.funds, tuple(stock.issues), detail, stock_origin=buy,
    )


def _short_cover_rows(equity: RealisedPnl):
    for sale in equity.sales:
        if sale.cash is None or not sale.fill.is_short:
            continue
        close = Execution("Stock short cover", sale.transaction, sale.fill.source)
        openings = (Execution("Stock short opening", match.buy.transaction, match.buy.source) for match in sale.matches)
        yield StrategyRow(
            "Equity short cover", "Closed", "Verified FIFO", sale.transaction.account_id,
            sale.fill.conid, sale.currency, sale.instrument, min(match.buy.moment.date() for match in sale.matches),
            sale.day, Fraction(abs(sale.fill.quantity)),
            contributions=(Contribution("equity", close, sale.day, sale.cash,
                                        Fraction(abs(sale.fill.quantity)), "shares"),),
            executions=_unique_executions((*openings, close)),
            detail="Opening sales and covering purchase are included in the realised equity result.",
        )


def _unique_executions(executions) -> tuple[Execution, ...]:
    return tuple({
        (item.source.version_id, item.label): item for item in executions
    }.values())


def _option_diagnostics(options: OptionsPnl, as_of: date):
    for row in options.events:
        if row.issue is None or row.matches or (row.kind == "Open" and row.quantity is not None):
            continue
        if row.day is not None and row.day > as_of:
            continue
        source = row.event.source if row.event else row.transaction.versions[0]
        attrs = source.attributes
        kind = {"P": "Written put", "C": "Written call"}.get(attrs.get("putCall"), "Option")
        if (attrs.get("buySell") == "BUY" and row.kind == "Open") or row.position == "Long":
            kind = "Purchased option"
        yield StrategyRow(
            kind, "Incomplete", "Unresolved evidence", row.transaction.account_id,
            str(attrs.get("underlyingConid") or ""), row.currency, attrs.get("underlyingSymbol") or row.instrument,
            row.day, None, executions=(Execution(row.kind, row.transaction, source),), issues=(row.issue,),
        )


@dataclass(frozen=True)
class UnderlyingIdentity:
    roots: dict[tuple[int, str], str]

    def __call__(self, account: int, conid: str) -> str:
        return self.roots.get((account, conid), conid)

    def expand(self, members: Iterable[tuple[int, str]]) -> frozenset[tuple[int, str]]:
        selected = set(members)
        roots = {(account, self(account, conid)) for account, conid in selected}
        return frozenset(selected | roots | {
            (account, conid) for (account, conid), root in self.roots.items()
            if (account, root) in roots
        })


def underlying_identity(options: OptionsPnl | None, equity: RealisedPnl | None) -> UnderlyingIdentity:
    groups = {}

    def root(account, conid):
        while (account, conid) in groups:
            conid = groups[account, conid]
        return conid

    def link(account, before, after):
        old, new = root(account, before), root(account, after)
        if old != new:
            groups[account, old] = new

    edges = {
        (row.adjustment.effective, row.transaction.account_id, row.adjustment.before.underlying,
         row.adjustment.after.underlying)
        for row in (options.events if options else ())
        if row.adjustment and row.adjustment.before.underlying != row.adjustment.after.underlying
    }
    for result in (equity.movements if equity else ()):
        movement = result.movement
        if result.applied and movement.kind == "Split":
            (account, before), (_, after) = movement.keys[0], movement.keys[-1]
            edges.add((movement.day, account, before, after))
    for _, account, before, after in sorted(edges):
        link(account, before, after)
    return UnderlyingIdentity({(account, conid): root(account, conid) for account, conid in groups})


def load_performance_replays(
    path: Path = SNAPSHOT_PATH, *, as_of: date, ownership_path: Path | None = None,
    history: History | None = None,
) -> tuple[OptionsPnl, RealisedPnl]:
    transactions, statements = read_history(path) if history is None else history
    return replay_performance(transactions, statements, path=path, as_of=as_of, ownership_path=ownership_path)


def replay_performance(
    transactions, statements, *, path: Path, as_of: date, ownership_path: Path | None = None,
) -> tuple[OptionsPnl, RealisedPnl]:
    if ownership_path is None and path.resolve() == SNAPSHOT_PATH:
        ownership_path = USER_DATABASE_PATH
    ownership = load_ownership(ownership_path) if ownership_path is not None else {}
    return project_performance_history(transactions, statements, ownership, as_of)


def project_performance_history(transactions, statements, ownership, as_of: date):
    """Replay one history with the supplied ownership decisions at its point-in-time cutoff."""
    options = replay_options_pnl(transactions, statements, as_of=as_of)
    equity = replay_realised_pnl(transactions, statements, options, ownership, as_of=as_of, track_holdings=True)
    return options, equity


def load_strategies(
    path: Path = SNAPSHOT_PATH, *, as_of: date | None = None, ownership_path: Path | None = None,
    history: History | None = None,
) -> Strategies:
    cutoff = as_of or date.today()
    options, equity = load_performance_replays(
        path, as_of=cutoff, ownership_path=ownership_path, history=history,
    )
    return project_strategies(options, equity, cutoff)


def project_strategies(options: OptionsPnl, equity: RealisedPnl, as_of: date) -> Strategies:
    parts = option_slices(options, as_of)
    cover = {
        index: tuple(Execution("Potential covering lot", lot.fill.transaction, lot.fill.source) for lot in lots)
        for index, lots in call_cover(parts, equity, options).items()
    }
    with localcontext(EXECUTION_CONTEXT):
        stock = _stock_slices(equity, as_of)
        rows = _assign_cash(parts, stock, cover)
        rows.extend(_stock_row(item) for item in stock)
        rows.extend(_short_cover_rows(equity))
        rows.extend(_option_diagnostics(options, as_of))
        for close, opening in roll_candidates(options, as_of):
            event = opening.event
            rows.append(StrategyRow(
                "Roll candidate", "Candidate", "Inferred roll", opening.transaction.account_id,
                event.contract.underlying, opening.currency,
                event.source.attributes.get("underlyingSymbol") or event.contract.underlying,
                opening.day, opening.day, Fraction(event.quantity) * Fraction(event.contract.multiplier),
                executions=(Execution("Possible roll close", close.transaction, close.event.source),
                            Execution("Possible roll opening", opening.transaction, event.source)),
                detail="Shared order reference and broker timestamp with matching deliverable exposure.",
            ))
    root = underlying_identity(options, equity)
    rows = [
        replace(row, underlying=root(row.account, row.underlying), contributions=tuple(
            replace(part, underlying=root(
                part.execution.transaction.account_id,
                broker_conid({"conid": part.execution.source.attributes.get("underlyingConid")})
                if part.measure != "equity" else row.underlying,
            ))
            for part in row.contributions
        ))
        for row in rows
    ]
    rows.sort(key=lambda row: (row.through or row.start or date.min, row.kind, row.instrument), reverse=True)
    return Strategies(
        as_of, equity.accounts | options.accounts, tuple(rows), parts,
        {account: coverage.through for account, coverage in equity.coverage.items()}, cover,
        tuple(root(part.account, part.exposure[-1].contract.underlying) for part in parts),
    )
