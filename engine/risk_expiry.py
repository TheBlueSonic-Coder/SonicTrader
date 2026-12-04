"""Historical gross strike cash concentration using reconciled option inventory."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Literal

from engine.broker_activity import broker_day
from engine.execution import EXECUTION_CONTEXT, broker_conid
from engine.option_contracts import Contract, nonstandard_deliverable
from engine.options_pnl import OptionRow, OptionsPnl
from engine.statement_coverage import Coverage, assess_coverage, with_account_closures
from engine.strategy_options import strike_requirement
from repository.sonictax_snapshot import Statement


@dataclass(frozen=True)
class ExpiryCoverage:
    account_id: int
    opened: date | None
    through: date | None
    status: Literal["Verified", "Before opening", "Closed", "Unavailable"]
    reason: str
    bracketed_weekend: bool
    closed: date | None = None

    @property
    def eligible(self) -> bool:
        return self.status == "Verified"


@dataclass(frozen=True)
class ExpiryPosition:
    account_id: int
    conid: str
    underlying: str
    symbol: str
    expiry: date
    strike: Decimal
    multiplier: Decimal
    contracts: Decimal
    strike_cash: Decimal


@dataclass(frozen=True)
class ExpiryUnderlying:
    conid: str
    symbol: str
    strike_cash: Decimal
    contracts: Decimal


@dataclass(frozen=True)
class ExpiryBucket:
    expiry: date
    total: Decimal
    share: Decimal
    positions: tuple[ExpiryPosition, ...]
    underlyings: tuple[ExpiryUnderlying, ...]


@dataclass(frozen=True)
class ExpiryCrowding:
    as_of: date
    currency: str
    total: Decimal | None
    buckets: tuple[ExpiryBucket, ...]
    positions: tuple[ExpiryPosition, ...]
    coverage: tuple[ExpiryCoverage, ...]
    excluded_count: int
    unknown_count: int

    @property
    def partial(self) -> bool:
        return bool(self.total is None or self.excluded_count or self.unknown_count
                    or any(account.status == "Unavailable" for account in self.coverage))


def _account_coverage(account: int, coverage: Coverage, as_of: date) -> ExpiryCoverage:
    before_opening = coverage.opened is not None and as_of < coverage.opened
    if before_opening:
        status, reason = "Before opening", "The account had not opened on this date."
    elif coverage.closed_before(as_of):
        status, reason = "Closed", "IBKR reported the account closed before this cutoff."
    elif coverage.opened is not None and coverage.through == as_of:
        status, reason = "Verified", ""
    else:
        status, reason = "Unavailable", coverage.limitation or "Statement coverage does not reach this date."

    bracketed_weekend = any(gap.start <= as_of <= gap.end for gap in coverage.gaps)
    return ExpiryCoverage(account, coverage.opened, coverage.through, status, reason, bracketed_weekend, coverage.closed)


def _statement_support(
    options: OptionsPnl, statements: tuple[Statement, ...], as_of: date, currency: str,
) -> tuple[dict[int, Coverage], set[tuple[int, str]]]:
    grouped = defaultdict(list)
    for statement in statements:
        grouped[statement.account_id].append(statement)

    coverages = {}
    unknown = set()
    for account, periods in grouped.items():
        activity = set()
        for statement in periods:
            for transfer in statement.transfers:
                attrs = transfer.attributes
                day = broker_day(attrs.get("date"))
                activity.add(day)
                if ((day is None or day <= as_of) and attrs.get("assetCategory") == "OPT"
                        and attrs.get("putCall") in (None, "", "P")
                        and attrs.get("currency") in (None, "", currency)):
                    identity = broker_conid(attrs) or f"transfer:{transfer.source.file_id}:{transfer.source.locator}"
                    unknown.add((account, identity))

        if account not in options.coverage:
            latest = max((end for statement in periods if (end := broker_day(statement.end))), default=as_of)
            coverages[account] = assess_coverage(periods, activity, latest, as_of)

    return coverages, unknown


def _observed(row: OptionRow, as_of: date) -> bool:
    if row.day is not None:
        return row.day <= as_of
    return row.issue is not None and row.issue.moment.date() <= as_of


def _potential_short_put(row: OptionRow, currency: str, known: set[Contract]) -> bool:
    if row.event is not None:
        return row.position == "Short" and row.event.contract.put_call == "P" and row.currency == currency

    # Explicit option terms narrow uncertainty. Missing tags on an unresolved event
    # can only be narrowed by the terms already observed for that contract identity.
    for version in row.transaction.versions:
        attrs = version.attributes
        right, raw_currency = attrs.get("putCall"), attrs.get("currency")
        if right not in (None, "", "P"):
            continue
        if row.kind != "Adjustment" and raw_currency not in (None, "", currency):
            continue
        if attrs.get("buySell") == "BUY" and attrs.get("openCloseIndicator") == "O":
            continue
        if right == "P" and raw_currency == currency:
            return True
        conid = broker_conid(attrs)
        contracts = {contract for contract in known if contract.conid == conid}
        if not contracts or any(contract.put_call == "P" and contract.currency == currency for contract in contracts):
            return True
    return False


def _components(positions: tuple[ExpiryPosition, ...]) -> tuple[ExpiryUnderlying, ...]:
    groups = defaultdict(list)
    for position in positions:
        groups[position.underlying].append(position)

    components = []
    for conid, members in groups.items():
        symbols = {item.symbol for item in members if item.symbol}
        symbol = symbols.pop() if len(symbols) == 1 else f"IBKR {conid}"
        components.append(ExpiryUnderlying(
            conid, symbol, sum((item.strike_cash for item in members), Decimal(0)),
            sum((item.contracts for item in members), Decimal(0)),
        ))
    return tuple(sorted(components, key=lambda item: (-item.strike_cash, item.symbol, item.conid)))


def expiry_crowding(
    options: OptionsPnl, *, as_of: date, currency: str, account_id: int | None = None,
    statements: tuple[Statement, ...] = (), closed_accounts: dict[int, date] | None = None,
) -> ExpiryCrowding:
    """Project end-of-day balances from an option replay bounded to the same date.

    Gross strike cash is strike × multiplier × positive open contracts. The
    eligible population is the standard 100-unit short put leg, including
    gross legs of spreads. Unknown, excluded and uncovered populations remain
    visible alongside the subtotal for supported balances.
    """
    statement_coverage, statement_unknown = _statement_support(options, statements, as_of, currency)
    by_account = with_account_closures(options.coverage | statement_coverage, closed_accounts or {})
    account_ids = set(options.accounts) | set(by_account) if account_id is None else {account_id}
    coverage = tuple(_account_coverage(account, by_account.get(account, Coverage(None, None)), as_of)
                     for account in sorted(account_ids))
    eligible = {entry.account_id for entry in coverage if entry.eligible}

    # Use the replay's proven underlying conid. The display symbol must come from
    # observed underlying metadata, never from a split of the option description.
    observed = tuple(row for row in options.events
                     if row.transaction.account_id in eligible and _observed(row, as_of))
    contracts = defaultdict(set)
    evidence = defaultdict(list)
    symbols = defaultdict(list)
    for row in observed:
        if row.event is None:
            continue
        account = row.transaction.account_id
        contract = row.event.contract
        contracts[account].add(contract)
        evidence[account, contract.conid].append(row.event.source.attributes)
        symbol = row.event.source.attributes.get("underlyingSymbol")
        if isinstance(symbol, str) and symbol.strip():
            symbols[account, contract.underlying].append((row.event.moment, symbol.strip()))

    unknown = {key for key in statement_unknown if key[0] in eligible}
    for row in observed:
        account = row.transaction.account_id
        if row.issue and row.quantity is None and _potential_short_put(row, currency, contracts[account]):
            conids = {broker_conid(v.attributes) for v in row.transaction.versions} - {""}
            unknown.update((account, conid) for conid in (conids or {f"record:{row.transaction.transaction_id}"}))

    excluded_count = 0
    positions = []
    with localcontext(EXECUTION_CONTEXT):
        for inventory in options.inventory:
            account, contract = inventory.account_id, inventory.contract
            if (account not in eligible or inventory.position != "Short"
                    or contract.put_call != "P" or contract.currency != currency):
                continue
            key = account, contract.conid
            quantity = inventory.quantity
            if (inventory.issue or quantity is None or inventory.through != as_of
                    or contract.expiry <= as_of or key in unknown):
                unknown.add(key)
                continue
            if quantity <= 0:
                continue
            if (contract.multiplier != 100 or contract.strike <= 0
                    or quantity != quantity.to_integral_value()
                    or any(nonstandard_deliverable(attrs) for attrs in evidence[key])):
                excluded_count += 1
                continue
            labels = symbols[account, contract.underlying]
            latest = max((moment for moment, _ in labels), default=None)
            current = {symbol for moment, symbol in labels if moment == latest}
            symbol = current.pop() if len(current) == 1 else f"IBKR {contract.underlying}"
            positions.append(ExpiryPosition(
                account, contract.conid, contract.underlying, symbol, contract.expiry, contract.strike,
                contract.multiplier, quantity, strike_requirement(contract, Fraction(quantity)),
            ))

        positions = tuple(sorted(positions, key=lambda item: (item.expiry, -item.strike_cash, item.account_id, item.conid)))
        has_verified_scope = bool(eligible) or any(entry.status == "Closed" for entry in coverage)
        total = sum((item.strike_cash for item in positions), Decimal(0)) if has_verified_scope else None
        dated = defaultdict(list)
        for item in positions:
            dated[item.expiry].append(item)
        buckets = []
        for expiry, members in sorted(dated.items()):
            members = tuple(members)
            subtotal = sum((item.strike_cash for item in members), Decimal(0))
            buckets.append(ExpiryBucket(expiry, subtotal, subtotal / total, members, _components(members)))

    return ExpiryCrowding(as_of, currency, total, tuple(buckets), positions, coverage, excluded_count, len(unknown))
