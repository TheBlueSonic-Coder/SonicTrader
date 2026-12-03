"""Source-backed, native-currency FIFO for equity closing executions."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from decimal import Decimal, localcontext
from fractions import Fraction
from itertools import groupby
from pathlib import Path
import re

from engine.broker_activity import broker_day, effective_version
from engine.equity_movements import Movement, MovementResult, equity_movements, execution_corroboration, funds_index
from engine.execution import (
    EXECUTION_CONTEXT, Cash, Issue, broker_conid, broker_number, event_day, fraction_decimal, trade_moment,
)
from engine.option_contracts import OptionEvent
from engine.options_pnl import OptionsPnl, replay_options_pnl
from engine.statement_coverage import Coverage, WeekendGap, assess_coverage
from repository.sonictax_snapshot import (
    History, SNAPSHOT_PATH, USER_DATABASE_PATH, BrokerTransaction, SnapshotError as SnapshotError, SourceVersion, Statement,
    StatementRef, broker_key, read_history,
)
from repository.transfer_ownership import (
    AccountPair, Ownership, OwnershipError as OwnershipError, load_ownership,
    revoke_ownership as revoke_ownership, save_ownership as save_ownership,
)


_MIN_MOMENT = datetime.min
_ZERO = Decimal(0)
_INCOMPLETE = "Incomplete opening history"


@dataclass(frozen=True)
class Fill:
    transaction: BrokerTransaction
    source: SourceVersion
    moment: datetime
    conid: str
    currency: str
    quantity: Decimal
    price: Decimal
    cash: Cash
    option_event: OptionEvent | None = None
    funds: tuple[StatementRef, ...] = ()

    @property
    def is_open(self) -> bool:
        return self.source.attributes.get("openCloseIndicator") == "O"

    @property
    def is_short(self) -> bool:
        return (self.quantity < 0) == self.is_open

    @property
    def is_mixed(self) -> bool:
        return self.source.attributes.get("openCloseIndicator") == "C;O"


@dataclass(frozen=True)
class Match:
    buy: Fill
    quantity: Decimal | Fraction
    buy_cash: Cash
    sale_cash: Cash
    movements: tuple[Movement, ...] = ()
    origin_per_share: Fraction = field(default=Fraction(1), repr=False, compare=False)


@dataclass(frozen=True)
class Sale:
    transaction: BrokerTransaction
    day: date | None
    instrument: str
    currency: str
    fill: Fill | None = None
    matches: tuple[Match, ...] = ()
    cash: Cash | None = None
    issue: Issue | None = None
    gaps: tuple[WeekendGap, ...] = ()
    residual_close: Fill | None = None


@dataclass(frozen=True)
class RealisedPnl:
    sales: tuple[Sale, ...]
    accounts: dict[int, str]
    coverage: dict[int, Coverage]
    movements: tuple[MovementResult, ...] = ()
    ownership: dict[AccountPair, Ownership] = field(default_factory=dict)
    history: EquityHistory | None = field(default=None, repr=False, compare=False)

    def filtered_sales(self, account_id: int | None, start: date | None, end: date | None) -> tuple[Sale, ...]:
        if start and end and start > end:
            raise ValueError("From date must be on or before To date.")
        return tuple(
            sale for sale in self.sales
            if (account_id is None or sale.transaction.account_id == account_id)
            and (start is None or (sale.day is not None and sale.day >= start))
            and (end is None or (sale.day is not None and sale.day <= end))
        )

    @staticmethod
    def currency_totals(sales: tuple[Sale, ...]) -> dict[str, Cash]:
        totals = {}
        for sale in sales:
            if sale.cash is not None:
                totals[sale.currency] = totals.get(sale.currency, Cash()) + sale.cash
        return dict(sorted(totals.items()))


def _display_value(versions: tuple[SourceVersion, ...], key: str) -> str:
    values = {str(version.attributes.get(key) or "") for version in versions}
    return values.pop() if len(values) == 1 else ""


def _equity(attributes: dict) -> bool:
    # A missing asset class could be a stock record and needs review.
    return attributes.get("assetCategory") in ("STK", "", None)


def _exit_candidate(attributes: dict) -> bool:
    if (attributes.get("buySell"), attributes.get("openCloseIndicator")) == ("SELL", "O"):
        return False
    return (attributes.get("buySell") == "SELL"
            or "C" in str(attributes.get("openCloseIndicator", "")).split(";")
            or str(attributes.get("quantity", "")).startswith("-"))


def _parse_fill(
    transaction: BrokerTransaction, source: SourceVersion, moment: datetime, option_event: OptionEvent | None,
    postings=(),
) -> Fill:
    attrs = source.attributes
    conid = broker_conid(attrs)
    if not conid or attrs.get("assetCategory") != "STK":
        raise ValueError("The equity instrument identity is incomplete.")
    notes = attrs.get("notes", "")
    flags = set(notes.split(";")) if isinstance(notes, str) else set()
    ordinary_flags = {"", "P", "FP", "IA"}
    side, indicator = attrs.get("buySell"), attrs.get("openCloseIndicator")
    shape = side, indicator
    long_shape = shape in (("BUY", "O"), ("SELL", "C"))
    exchange = attrs.get("transactionType") == "ExchTrade"
    marker = ("A" if option_event.kind == "Assignment" else "Ex") if option_event else None
    ordinary = exchange and flags <= ordinary_flags and (
        long_shape or (option_event is None and shape in (("SELL", "O"), ("BUY", "C")))
    )
    delivered = (
        long_shape and marker is not None and flags <= ordinary_flags | {marker}
        and (exchange or (attrs.get("transactionType") == "BookTrade" and marker in flags))
    )
    reinvested = exchange and shape == ("BUY", "O") and bool(flags & {"R", "RP"}) and flags <= ordinary_flags | {"R", "RP"}
    fractional = (shape == ("SELL", "C") and "LF" in flags and flags <= ordinary_flags | {"LF"}
                  and (exchange or attrs.get("transactionType") == "FracShare"))
    tax_lot_election = exchange and shape == ("SELL", "C") and "LI" in flags and flags <= ordinary_flags | {"LI"}
    mixed = exchange and shape == ("SELL", "C;O") and flags <= ordinary_flags
    if not isinstance(notes, str) or not (ordinary or delivered or reinvested or fractional or tax_lot_election or mixed):
        raise ValueError("A supported stock execution shape or a verified stock delivery is required.")
    currency = attrs.get("currency")
    if (not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency)
            or attrs.get("ibCommissionCurrency") != currency):
        raise ValueError("Trade currency is missing or differs from the commission currency.")
    quantity, price, proceeds, commission, taxes, net = (
        broker_number(attrs.get(key)) for key in ("quantity", "tradePrice", "proceeds", "ibCommission", "taxes", "netCash")
    )
    if not quantity or (quantity > 0) != (attrs.get("buySell") == "BUY") or price <= 0:
        raise ValueError("Execution side, signed quantity or price is inconsistent.")
    cash = Cash(proceeds, commission, taxes)
    if proceeds != -quantity * price or net != cash.net:
        raise ValueError("Broker proceeds or net cash do not reconcile to price, quantity and direct costs.")
    if fractional and quantity == quantity.to_integral_value():
        raise ValueError("The LF execution does not establish a fractional stock sale.")
    needs_funds = reinvested or fractional or mixed
    funds = execution_corroboration(postings, attrs) if needs_funds else ()
    if needs_funds and not funds:
        raise ValueError("The stock execution lacks unique matching Statement of Funds evidence.")
    return Fill(transaction, source, moment, conid, currency, quantity, price, cash, option_event, funds)


@dataclass(frozen=True)
class Lot:
    fill: Fill
    quantity: Fraction
    cash: Cash
    consumed: Fraction = Fraction(0)
    movements: tuple[Movement, ...] = ()
    origin_per_share: Fraction = Fraction(1)

    @property
    def remaining(self) -> Fraction:
        return self.quantity - self.consumed

    def take(self, quantity: Fraction) -> "Lot":
        return Lot(self.fill, quantity, self.cash.share_portion(self.consumed, self.consumed + quantity, self.quantity),
                   movements=self.movements, origin_per_share=self.origin_per_share)


@dataclass
class EquityHistory:
    checkpoints: dict[tuple[int, str], list[tuple[datetime, tuple[Lot, ...]]]] = field(
        default_factory=lambda: defaultdict(list),
    )
    blockers: dict[tuple[int, str], Issue] = field(default_factory=dict)
    openings: list[Fill] = field(default_factory=list)
    remaining_shorts: dict[tuple[int, str], tuple[Lot, ...]] = field(default_factory=dict)

    def issue_at(self, key: tuple[int, str], moment: datetime) -> Issue | None:
        return _position_issue(self.blockers, key, moment)


def _quantity(value: Fraction) -> Decimal | Fraction:
    decimal = fraction_decimal(value)
    return decimal if Fraction(decimal) == value else value


def _consume(lots: list[Lot], quantity: Fraction, indexes=None) -> tuple[list[Lot], list[Lot]]:
    chosen, remaining = [], []
    for index, lot in enumerate(lots):
        used = min(lot.remaining, quantity) if indexes is None or index in indexes else Fraction(0)
        if used:
            chosen.append(lot.take(used))
            quantity -= used
        if used < lot.remaining:
            remaining.append(replace(lot, consumed=lot.consumed + used) if used else lot)
    return chosen, remaining


def _lot_order(lot: Lot):
    transaction = lot.fill.transaction
    return lot.fill.moment, transaction.broker_id, broker_key(transaction)


def _position_issue(blockers, key, moment):
    candidates = (blockers.get(scope) for scope in (key, (key[0], "")))
    return min((issue for issue in candidates if issue is not None and issue.moment <= moment),
               key=lambda issue: issue.moment, default=None)


def _block(blockers, key, issue: Issue) -> None:
    existing = blockers.get(key)
    if existing is None or issue.moment < existing.moment:
        blockers[key] = issue


def _apply_movement(m, lots, currencies, ownership) -> MovementResult:
    old_key, new_key = m.keys[0], m.keys[-1]
    original = lots[old_key]
    amount = sum((lot.remaining for lot in original), Fraction(0))
    if currencies.get(old_key) not in (None, m.currency) or currencies.get(new_key) not in (None, m.currency):
        return MovementResult(m, "The movement currency conflicts with the verified FIFO lots.")
    if m.kind == "Transfer":
        decision = ownership.get(m.pair)
        if decision is None or not decision.covers(m.day):
            return MovementResult(m, "Common beneficial ownership is unconfirmed on the transfer date.")
        indexes = None
        if m.lot_day:
            indexes = {
                i for i, lot in enumerate(original)
                if lot.fill.moment.date() == m.lot_day and (m.lot_time is None or lot.fill.moment == m.lot_time)
            }
            if (len({original[i].fill.transaction.transaction_id for i in indexes}) != 1
                    or sum((original[i].remaining for i in indexes), Fraction(0)) < m.quantity):
                return MovementResult(m, "The original broker lot evidence conflicts with available donor inventory.")
        elif amount < m.quantity:
            return MovementResult(m, "The donor has insufficient verified FIFO inventory.")
        moved, remaining = _consume(original, m.quantity, indexes)
        received = [replace(lot, movements=lot.movements + (m,)) for lot in moved]
        lots[old_key] = remaining
        lots[new_key] = sorted(lots[new_key] + received, key=_lot_order)
        currencies[new_key] = m.currency
        return MovementResult(m, m.detail, True)

    if not amount or (m.quantity is not None and m.quantity != amount):
        return MovementResult(m, "The stock split removal does not reconcile to the verified opening holding.")
    if new_key != old_key and lots[new_key]:
        return MovementResult(m, "The replacement security already has a verified holding.")
    entitlement = amount * m.ratio
    actual = m.received if m.quantity is not None else amount + m.received
    if actual <= 0 or abs(actual - entitlement) > m.half_unit:
        return MovementResult(m, "The split quantity is outside the documented ratio and rounding bound.")
    updated = []
    for lot in original:
        carried = lot.take(lot.remaining)
        updated.append(replace(carried, quantity=lot.remaining * actual / amount,
                               movements=lot.movements + (m,), origin_per_share=lot.origin_per_share * amount / actual))
    lots[old_key] = []
    lots[new_key] = updated
    currencies[new_key] = m.currency
    reason = m.detail if actual == entitlement else f"{m.detail} · broker-rounded receipt"
    return MovementResult(m, reason, True)


def _verified_residual(
    fill: Fill, next_fill: Fill | None, opening_lots: list[Lot], history: Coverage,
    blockers, movement_days,
) -> Fill | None:
    if next_fill is None or next_fill.is_open or next_fill.is_short or next_fill.is_mixed:
        return None
    key = fill.transaction.account_id, fill.conid
    if next_fill.currency != fill.currency or history.through is None or next_fill.moment.date() > history.through:
        return None
    if _position_issue(blockers, key, next_fill.moment) or any(
        fill.moment.date() <= day <= next_fill.moment.date()
        for scope in (key, (key[0], "")) for day in movement_days.get(scope, ())
    ):
        return None
    for execution in (fill, next_fill):
        if any(execution.source.attributes.get(field) not in (None, "", "0")
               for field in ("origTransactionID", "relatedTransactionID", "positionActionID")):
            return None
    models = {execution.source.attributes.get("model") or ""
              for execution in (fill, next_fill, *(lot.fill for lot in opening_lots))}
    if len(models) != 1:
        return None
    remaining = sum((lot.remaining for lot in opening_lots), Fraction(0)) + Fraction(fill.quantity)
    return next_fill if remaining > 0 and remaining == -Fraction(next_fill.quantity) else None


def _replay(positions, coverage, issues, movements, ownership, equity_history=None):
    rows, movement_results = [], []
    lots = defaultdict(list)
    shorts = defaultdict(list)
    currencies = {}
    blockers = {key: min(values, key=lambda issue: issue.moment) for key, values in issues.items() if values}
    on_day = defaultdict(list)
    by_day = defaultdict(list)
    touches = Counter()
    movement_days = defaultdict(set)
    next_executions = {}

    def checkpoint(key, moment):
        if equity_history is not None:
            equity_history.checkpoints[key].append((moment, tuple(lots[key])))

    for key, fills in positions.items():
        if any(fill.is_mixed for fill in fills):
            ordered = sorted(fills, key=lambda fill: fill.moment)
            groups = [tuple(group) for _, group in groupby(ordered, key=lambda fill: fill.moment)]
            for current, following in zip(groups, groups[1:]):
                if len(current) == len(following) == 1 and current[0].is_mixed:
                    next_executions[current[0].transaction.transaction_id] = following[0]
        for fill in fills:
            day = fill.moment.date()
            by_day[day].append(fill)
            touches[day, key] += 1
    for key, values in issues.items():
        for issue in values:
            touches[issue.moment.date(), key] += 1
    for movement in movements:
        on_day[movement.day].append(movement)
        for key in set(movement.keys):
            touches[movement.day, key] += 1
            movement_days[key].add(movement.day)

    for day in sorted(by_day.keys() | on_day.keys()):
        midnight = datetime.combine(day, time.min)
        for movement in on_day[day]:
            reason = movement.problem
            if not reason and any(touches[day, key] > 1 or touches[day, (key[0], "")] for key in movement.keys):
                reason = "The order of same-day executions or movements is ambiguous."
            if not reason and any(_position_issue(blockers, key, midnight) for key in movement.keys):
                reason = "Earlier unresolved evidence affects one of the movement positions."
            if not reason and any(shorts.get(key) for key in movement.keys):
                reason = "A movement affecting verified short inventory requires separate evidence."
            if not reason and any(coverage[key[0]].through is None or coverage[key[0]].through < day for key in movement.keys):
                reason = "Verified opening history and coverage are required for every movement account."
            result = MovementResult(movement, reason) if reason else _apply_movement(movement, lots, currencies, ownership)
            movement_results.append(result)
            if result.applied:
                for key in dict.fromkeys(movement.keys):
                    checkpoint(key, midnight)
            if not result.applied:
                status = "Transfer" if movement.kind == "Transfer" else "Corporate action"
                for key in movement.keys:
                    _block(blockers, key, Issue(midnight, status, result.reason, movement.sources))

        by_day[day].sort(key=lambda fill: (fill.moment, fill.transaction.broker_id))
        for moment, group in groupby(by_day[day], key=lambda fill: fill.moment):
            by_position = defaultdict(list)
            for fill in group:
                by_position[fill.transaction.account_id, fill.conid].append(fill)
            for key, fills in by_position.items():
                if not _position_issue(blockers, key, moment) and (
                    len({fill.quantity > 0 for fill in fills}) > 1 or len({fill.is_short for fill in fills}) > 1
                ):
                    _block(blockers, key, Issue(moment, "Ambiguous ordering",
                          "Buy and sell executions have the same broker timestamp.",
                          tuple(ref for fill in fills for ref in fill.source.occurrences)))
                for fill in fills:
                    history = coverage.get(key[0])
                    if history is None:
                        # This account has no sales or movements in the calculation.
                        continue
                    problem = _position_issue(blockers, key, moment)
                    if history.through is None or day > history.through:
                        problem = Issue(moment, _INCOMPLETE, history.limitation, history.evidence)
                    if problem is None and currencies.get(key) not in (None, fill.currency):
                        problem = Issue(moment, "Currency change", "Trade currency changes within this account and equity.",
                                        fill.source.occurrences)
                        _block(blockers, key, problem)
                    fifo = shorts if fill.is_short else lots
                    opposite = lots if fill.is_short else shorts
                    if problem is None and opposite.get(key):
                        problem = Issue(moment, "Unsupported execution", "Crossing between long and short inventory requires separate evidence.",
                                        fill.source.occurrences)
                        _block(blockers, key, problem)
                    if fill.is_open:
                        if problem is None:
                            currencies[key] = fill.currency
                            fifo[key].append(Lot(fill, abs(Fraction(fill.quantity)), fill.cash))
                            if equity_history is not None:
                                equity_history.openings.append(fill)
                            if not fill.is_short:
                                checkpoint(key, moment)
                        continue
                    quantity = abs(Fraction(fill.quantity))
                    residual = None
                    if problem is None and fill.is_mixed:
                        residual = _verified_residual(
                            fill, next_executions.get(fill.transaction.transaction_id), fifo[key],
                            history, blockers, movement_days,
                        )
                        if residual is None:
                            problem = Issue(moment, "Unsupported execution",
                                            "The C;O sale lacks a verified long holding and an unambiguous close of the exact residual.",
                                            fill.source.occurrences + fill.funds)
                            _block(blockers, key, problem)
                    if problem is None and sum((lot.remaining for lot in fifo[key]), Fraction(0)) < quantity:
                        side = "short cover" if fill.is_short else "sale"
                        problem = Issue(moment, _INCOMPLETE, f"The {side} exceeds the verified opening quantity.",
                                        fill.source.occurrences)
                        _block(blockers, key, problem)
                    sale = Sale(fill.transaction, day, fill.source.attributes.get("symbol") or fill.conid, fill.currency,
                                fill=fill, issue=problem, gaps=history.gaps_for(day))
                    if problem is not None:
                        rows.append(sale)
                        continue
                    matched, fifo[key] = _consume(fifo[key], quantity)
                    if not fill.is_short:
                        checkpoint(key, moment)
                    used, matches = Fraction(0), []
                    for lot in matched:
                        next_used = used + lot.quantity
                        matches.append(Match(lot.fill, _quantity(lot.quantity), lot.cash,
                                             fill.cash.share_portion(used, next_used, quantity), lot.movements,
                                             lot.origin_per_share))
                        used = next_used
                    cash = sum((part.buy_cash + part.sale_cash for part in matches), Cash())
                    rows.append(replace(sale, matches=tuple(matches), cash=cash, residual_close=residual))
    if equity_history is not None:
        equity_history.blockers.update(blockers)
        equity_history.remaining_shorts.update((key, tuple(balance)) for key, balance in shorts.items() if balance)
    return rows, tuple(movement_results)


def load_realised_pnl(
    path: Path = SNAPSHOT_PATH, *, as_of: date | None = None, ownership_path: Path | None = None,
    history: History | None = None,
) -> RealisedPnl:
    transactions, statements = read_history(path) if history is None else history
    as_of = as_of or date.today()
    options = replay_options_pnl(transactions, statements, as_of=as_of)
    if ownership_path is None and path.resolve() == SNAPSHOT_PATH:
        ownership_path = USER_DATABASE_PATH
    ownership = load_ownership(ownership_path) if ownership_path is not None else {}
    return replay_realised_pnl(transactions, statements, options, ownership, as_of=as_of)


def replay_realised_pnl(
    transactions: tuple[BrokerTransaction, ...], statements: tuple[Statement, ...], options: OptionsPnl,
    ownership: dict[AccountPair, Ownership], *, as_of: date, track_holdings: bool = False,
) -> RealisedPnl:
    deliveries = {
        (row.delivery.transaction.transaction_id, row.delivery.source.version_id): row.event
        for row in options.events if row.delivery is not None and row.event is not None
    }
    accounts = {}
    activity = defaultdict(set)
    account_statements = defaultdict(list)
    positions = defaultdict(list)
    issues = defaultdict(list)
    through = {}
    sales = []
    equity_history = EquityHistory() if track_holdings else None
    postings = funds_index(statements)
    movements = equity_movements(transactions, statements, postings)
    if track_holdings:
        movements = tuple(movement for movement in movements if movement.day <= as_of)
    for movement in movements:
        for account, _ in movement.keys:
            through[account] = max(through.get(account, movement.day), movement.day)

    for statement in statements:
        account_statements[statement.account_id].append(statement)
        for transfer in statement.transfers:
            attrs = transfer.attributes
            if track_holdings:
                accounts.setdefault(statement.account_id, f"IBKR · {attrs['accountId']}")
            day = broker_day(attrs.get("date"))
            activity[statement.account_id].add(day)

    with localcontext(EXECUTION_CONTEXT):
        for transaction in transactions:
            account = transaction.account_id
            accounts[account] = f"{transaction.broker} · {transaction.account}"
            versions = transaction.versions
            days = {event_day(transaction.kind, source.attributes) for source in versions}
            activity[account].update(days)
            if transaction.kind != "trade" or not any(_equity(v.attributes) for v in versions):
                continue
            exit_candidate = transaction.kind == "trade" and any(
                _equity(v.attributes) and _exit_candidate(v.attributes) for v in versions
            )
            day = next(iter(days)) if len(days) == 1 else None
            if track_holdings and all(day is not None and day > as_of for day in days):
                continue
            if exit_candidate and day:
                through[account] = max(through.get(account, day), day)
            selected = effective_version(transaction)
            moment = trade_moment(selected.attributes) if selected and transaction.kind == "trade" else None
            evidence = tuple(ref for version in versions for ref in version.occurrences)
            issue_day = min(days) if None not in days else None
            issue_moment = moment or (datetime.combine(issue_day, time.min) if issue_day else _MIN_MOMENT)
            if selected is None:
                issue = Issue(issue_moment, "Unresolved source version", "The broker record has competing source versions.", evidence)
            else:
                try:
                    if moment is None:
                        raise ValueError("The equity execution date or time is missing or inconsistent.")
                    option_event = deliveries.get((transaction.transaction_id, selected.version_id))
                    fill = _parse_fill(transaction, selected, moment, option_event,
                                       postings.get((account, transaction.broker_id), []))
                except ValueError as exc:
                    issue = Issue(issue_moment, "Unsupported execution", str(exc), evidence)
                else:
                    positions[account, fill.conid].append(fill)
                    if fill.is_open and fill.is_short:
                        through[account] = max(through.get(account, fill.moment.date()), fill.moment.date())
                    continue
            for conid in {broker_conid(version.attributes) for version in versions}:
                issues[account, conid].append(issue)
            if exit_candidate:
                sales.append(Sale(transaction, day, _display_value(versions, "symbol") or _display_value(versions, "conid"),
                                  _display_value(versions, "currency"), issue=issue))

        if track_holdings:
            # Trade accounts already have full statement coverage from the option replay.
            coverage = dict(options.coverage)
            for account in account_statements.keys() - coverage.keys():
                coverage[account] = assess_coverage(account_statements[account], activity[account], as_of, as_of)
        else:
            coverage = {
                account: assess_coverage(account_statements[account], activity[account], end, as_of)
                for account, end in through.items()
            }
        reconciled, movement_results = _replay(positions, coverage, issues, movements, ownership, equity_history)
        sales.extend(reconciled)

    sales.sort(key=lambda sale: (sale.day or date.min, broker_key(sale.transaction)), reverse=True)
    return RealisedPnl(tuple(sales), dict(sorted(accounts.items(), key=lambda item: item[1])), coverage,
                       movement_results, ownership, equity_history)
