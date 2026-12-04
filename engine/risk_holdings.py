"""Source-dated equity lots for an exact underlying in the pre-trade review."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Literal

from engine.equity_holdings import EquityHoldings, project_equity_holdings
from engine.execution import EXECUTION_CONTEXT, broker_conid, per_share
from engine.risk_pretrade_context import BrokerSharePosition, dated_stock_positions
from engine.statement_coverage import Coverage, verified_account_closures, with_account_closures
from engine.strategies import project_performance_history, underlying_identity
from repository.sonictax_snapshot import History
from repository.transfer_ownership import load_ownership
from repository.user_store import load_account_closures


AccountStatus = Literal["Verified", "Before opening", "Closed", "Stale", "Partial", "Unavailable"]
HoldingsStatus = Literal["Verified", "Stale", "Partial", "Unavailable"]


@dataclass(frozen=True)
class PretradeHoldingLot:
    acquired: date
    shares: Fraction
    origin: Literal["Put assignment", "Call exercise", "Stock purchase", "Short sale"]
    origin_conid: str
    short: bool
    currency: str
    opening_amount: Decimal
    acquisition_account_id: int
    acquisition_version_id: int
    option_event_version_id: int | None
    shares_at_acquisition: Fraction


@dataclass(frozen=True)
class PretradeHoldingCurrency:
    currency: str
    long_shares: Fraction
    short_shares: Fraction
    assigned_shares: Fraction
    stock_cost: Decimal
    assigned_stock_cost: Decimal
    short_proceeds: Decimal


@dataclass(frozen=True)
class PretradeHoldingSnapshot:
    through: date
    long_shares: Fraction
    short_shares: Fraction
    assigned_shares: Fraction
    stock_cost: Decimal | None
    assigned_stock_cost: Decimal | None
    short_proceeds: Decimal | None
    costs_by_currency: tuple[PretradeHoldingCurrency, ...]
    lots: tuple[PretradeHoldingLot, ...]

    @property
    def average_stock_cost(self) -> Decimal | None:
        return per_share(self.stock_cost, self.long_shares)


@dataclass(frozen=True)
class PretradeHoldingAccount:
    account_id: int
    security_conid: str
    status: AccountStatus
    through: date | None
    reason: str
    other_currencies: tuple[str, ...]
    current: PretradeHoldingSnapshot | None = None
    last_observed: PretradeHoldingSnapshot | None = None
    closed: date | None = None
    broker_position: BrokerSharePosition | None = None

    @property
    def long_shares(self) -> Fraction | None:
        return self.current.long_shares if self.current else None

    @property
    def short_shares(self) -> Fraction | None:
        return self.current.short_shares if self.current else None

    @property
    def assigned_shares(self) -> Fraction | None:
        return self.current.assigned_shares if self.current else None

    @property
    def stock_cost(self) -> Decimal | None:
        return self.current.stock_cost if self.current else None

    @property
    def lots(self) -> tuple[PretradeHoldingLot, ...]:
        return self.current.lots if self.current else ()


@dataclass(frozen=True)
class PretradeHoldings:
    as_of: date
    underlying: str
    currency: str
    status: HoldingsStatus
    accounts: tuple[PretradeHoldingAccount, ...]
    reason: str
    current: PretradeHoldingSnapshot | None

    @property
    def long_shares(self) -> Fraction | None:
        return self.current.long_shares if self.current else None

    @property
    def short_shares(self) -> Fraction | None:
        return self.current.short_shares if self.current else None

    @property
    def assigned_shares(self) -> Fraction | None:
        return self.current.assigned_shares if self.current else None

    @property
    def stock_cost(self) -> Decimal | None:
        return self.current.stock_cost if self.current else None


@dataclass(frozen=True)
class PretradeHoldingsSource:
    as_of: date
    holdings: EquityHoldings
    broker_positions: dict[tuple[int, str], BrokerSharePosition] = field(default_factory=dict)


@dataclass(frozen=True)
class AccountShareCount:
    account_id: int
    conid: str
    quantity: Fraction
    source: Literal["IBKR Open Positions", "Holdings replay"]
    replay_disagrees: bool = False


@dataclass(frozen=True)
class ShareExposure:
    status: Literal["Verified", "Verified subtotal", "Separate accounts", "Unavailable"]
    accounts: tuple[AccountShareCount, ...]
    existing: Fraction | None
    added: int
    combined: Fraction | None
    increase: Fraction | None


def share_exposure(holdings: PretradeHoldings | None, delivered_shares: int) -> ShareExposure:
    """Compare net shares using dated quantities, independently of cost and lot coverage."""
    if holdings is None or not holdings.accounts:
        return ShareExposure("Unavailable", (), None, delivered_shares, None, None)

    active = tuple(item for item in holdings.accounts if item.status not in ("Before opening", "Closed"))
    counts = []
    for item in active:
        if position := item.broker_position:
            quantity = Fraction(position.quantity)
            current = item.current
            counts.append(AccountShareCount(
                item.account_id, position.conid, quantity, "IBKR Open Positions",
                replay_disagrees=current is not None and current.long_shares - current.short_shares != quantity,
            ))
        elif current := item.current:
            counts.append(AccountShareCount(item.account_id, item.security_conid,
                                           current.long_shares - current.short_shares, "Holdings replay"))
    observed = tuple(counts)
    if active and not observed:
        return ShareExposure("Unavailable", (), None, delivered_shares, None, None)
    if len({item.conid for item in observed if item.quantity}) > 1:
        return ShareExposure("Separate accounts", observed, None, delivered_shares, None, None)
    existing = sum((item.quantity for item in observed), Fraction())
    status = "Verified" if len(observed) == len(active) else "Verified subtotal"
    return ShareExposure(status, observed, existing, delivered_shares, existing + delivered_shares,
                         delivered_shares / existing if existing > 0 else None)


def load_pretrade_holdings(
    *, history: History, ownership_path: Path, as_of: date, closed_accounts: dict[int, date] | None = None,
) -> PretradeHoldingsSource:
    """Project official open FIFO lots using the local ownership decisions."""
    transactions, statements = history
    options, equity = project_performance_history(transactions, statements, load_ownership(ownership_path), as_of)
    holdings = project_equity_holdings(equity, underlying_identity(options, equity), as_of, None)
    closures = (verified_account_closures(history, load_account_closures(ownership_path))
                if closed_accounts is None else closed_accounts)
    holdings = replace(holdings, coverage=with_account_closures(holdings.coverage, closures))
    return PretradeHoldingsSource(as_of, holdings, dated_stock_positions(statements, as_of))


def _currency_breakdown(currency: str, lots: list[PretradeHoldingLot]) -> PretradeHoldingCurrency:
    longs = tuple(lot for lot in lots if not lot.short)
    shorts = tuple(lot for lot in lots if lot.short)
    assigned = tuple(lot for lot in longs if lot.origin == "Put assignment")
    return PretradeHoldingCurrency(
        currency, sum((lot.shares for lot in longs), Fraction()), sum((lot.shares for lot in shorts), Fraction()),
        sum((lot.shares for lot in assigned), Fraction()), sum((lot.opening_amount for lot in longs), Decimal(0)),
        sum((lot.opening_amount for lot in assigned), Decimal(0)), sum((lot.opening_amount for lot in shorts), Decimal(0)),
    )


def _snapshot(day: date, currency: str, lots: tuple[PretradeHoldingLot, ...]) -> PretradeHoldingSnapshot:
    denominations = defaultdict(list)
    for lot in lots:
        denominations[lot.currency].append(lot)
    with localcontext(EXECUTION_CONTEXT):
        values = tuple(_currency_breakdown(native, rows) for native, rows in sorted(denominations.items()))
        local = next((item for item in values if item.currency == currency), _currency_breakdown(currency, []))
        total_long = sum((item.long_shares for item in values), Fraction())
        total_short = sum((item.short_shares for item in values), Fraction())
        total_assigned = sum((item.assigned_shares for item in values), Fraction())
        return PretradeHoldingSnapshot(
            day, total_long, total_short, total_assigned,
            local.stock_cost if local.long_shares == total_long else None,
            local.assigned_stock_cost if local.assigned_shares == total_assigned else None,
            local.short_proceeds if local.short_shares == total_short else None, values, lots,
        )


def _holding_account(
    source: PretradeHoldingsSource, account: int, underlying: str, currency: str,
) -> PretradeHoldingAccount:
    holdings, day = source.holdings, source.as_of
    root = holdings.identity(account, underlying)
    coverage = holdings.coverage.get(account, Coverage(None, None))
    through = coverage.through
    if coverage.opened is not None and day < coverage.opened:
        return PretradeHoldingAccount(
            account, root, "Before opening", None, "The account had not opened on the selected date.", (),
            current=_snapshot(day, currency, ()),
        )
    if coverage.closed_before(day):
        return PretradeHoldingAccount(
            account, root, "Closed", through, "IBKR reported the account closed before this cutoff.", (),
            current=_snapshot(day, currency, ()), closed=coverage.closed,
        )
    scope = tuple(row for row in holdings.balances if row.account == account and row.underlying == root)
    other = tuple(sorted({row.currency for row in scope if row.currency != currency}))
    broker_position = source.broker_positions.get((account, underlying))
    if through is None:
        return PretradeHoldingAccount(
            account, root, "Unavailable", None,
            coverage.limitation or "No verified statement coverage reaches this account.", other,
            broker_position=broker_position,
        )

    issues = [row.issue for row in scope if row.issue]
    issues.extend(issue for (owner, conid), issue in holdings.unresolved
                  if owner == account and (not conid or holdings.identity(account, conid) == root))
    blockers = tuple(issue for issue in issues if issue.moment.date() <= through)
    if blockers:
        earliest = min(blockers, key=lambda problem: problem.moment)
        return PretradeHoldingAccount(
            account, root, "Partial", earliest.moment.date(),
            f"{earliest.status}. {earliest.reason}", other,
            broker_position=broker_position,
        )

    lots = []
    for row in scope:
        for lot in row.lots:
            event = lot.fill.option_event
            if row.short:
                origin = "Short sale"
            elif event and event.kind == "Assignment" and event.contract.put_call == "P":
                origin = "Put assignment"
            elif event and event.kind == "Exercise" and event.contract.put_call == "C":
                origin = "Call exercise"
            else:
                origin = "Stock purchase"
            opening_amount = lot.cash.net if row.short else lot.cash.net.copy_negate()
            lots.append(PretradeHoldingLot(
                lot.fill.moment.date(), lot.remaining, origin, lot.fill.conid, row.short, row.currency,
                opening_amount, lot.fill.transaction.account_id, lot.fill.source.version_id,
                event.source.version_id if event else None, lot.remaining * lot.origin_per_share,
            ))

    observed = _snapshot(through, currency, tuple(sorted(lots, key=lambda lot: lot.acquired, reverse=True)))
    if through != day:
        return PretradeHoldingAccount(
            account, root, "Stale", through, coverage.limitation or "Verified holdings end before the selected date.",
            other, last_observed=observed, broker_position=broker_position,
        )
    return PretradeHoldingAccount(account, root, "Verified", through, "", other, current=observed,
                                 broker_position=broker_position)


def pretrade_holdings(
    source: PretradeHoldingsSource, *, underlying: str, currency: str, account: int | None = None,
) -> PretradeHoldings:
    """Report the chosen current share units separately from stale account snapshots.

    Security identity comes from the broker conid and evidence-backed aliases
    within each account. Quantities for different surviving conids stay
    separate even when an older conid links to both across accounts. The
    assignment subset contains verified long stock originating in a put delivery.
    Share counts include all native currencies. Cash stays in each denomination.
    """
    if not underlying or broker_conid({"conid": underlying}) != underlying:
        raise ValueError("Choose a verified broker underlying conid.")

    holdings = source.holdings
    account_ids = {account} if account is not None else set(holdings.accounts) | set(holdings.coverage)
    accounts = tuple(_holding_account(source, owner, underlying, currency) for owner in sorted(account_ids))
    current = tuple(item for item in accounts if item.current is not None)
    current_conids = {item.security_conid for item in current if item.lots}
    status: HoldingsStatus
    snapshot = None
    if len(current_conids) > 1:
        status, reason = "Partial", "Accounts have different surviving security identifiers. See the separate quantities."
    elif accounts and len(current) == len(accounts):
        status, reason = "Verified", ""
        snapshot = _snapshot(source.as_of, currency, tuple(lot for item in current for lot in item.lots))
    elif any(item.status in ("Verified", "Partial") for item in accounts):
        status, reason = "Partial", "Current holdings are incomplete across the requested accounts."
    elif any(item.status == "Stale" for item in accounts):
        status, reason = "Stale", "Only earlier verified holdings are available."
    else:
        status, reason = "Unavailable", "Current holdings evidence is unavailable."
    return PretradeHoldings(source.as_of, underlying, currency, status, accounts, reason, snapshot)
