"""Scoped facts from SonicTrade's existing read-only IBKR observer."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import re


_CASH_LABELS = {
    "$LEDGER-SettledCash": "Settled cash (currency ledger)",
    "SettledCash": "Settled cash (account summary)",
    "AvailableFunds": "Available funds (broker)",
    "ExcessLiquidity": "Excess liquidity (broker)",
}


@dataclass(frozen=True)
class ObservedCash:
    label: str
    currency: str
    amount: Decimal
    received: datetime


@dataclass(frozen=True)
class RiskObserver:
    status: str
    accounts: tuple[str, ...] = ()
    account: str | None = None
    synchronized: datetime | None = None
    exact_shares: Decimal | None = None
    cash: tuple[ObservedCash, ...] = ()


def observe_risk(connection, *, account: str | None = None, underlying: str | None = None) -> RiskObserver:
    """Capture the current observer on its event loop. Never starts or refreshes a subscription."""
    book = connection.book
    connected = connection.connection_status == "Connected"
    accounts = tuple(sorted({identifier for identifier in book.accounts if identifier.upper() not in {"ALL", "BASE"}}))
    paper = {identifier for identifier in accounts if re.fullmatch(r"DU[0-9]+", identifier.upper())}
    if connected and (account in paper or accounts and len(paper) == len(accounts)):
        return RiskObserver("Paper session")
    ready = (connected and connection.account_status == "Synchronized"
             and connection.sync_time is not None and book.positions_complete and book.summary_complete)
    if not ready or not accounts:
        return RiskObserver(connection.account_status if connection.account_status != "Synchronized" else "Unavailable")

    eligible = tuple(identifier for identifier in accounts if identifier not in paper)
    if not eligible:
        return RiskObserver("Unavailable")
    if len(accounts) == 1 and account is None:
        account = eligible[0]
    accounts = eligible
    if account not in accounts:
        return RiskObserver("Select broker account", accounts, synchronized=connection.sync_time)

    shares = None
    if underlying is not None and re.fullmatch(r"[1-9]\d{0,18}", underlying):
        position = book.positions.get((account, int(underlying)))
        if position is not None and position[0].kind == "STK" and position[1] is not None and position[1].is_finite():
            shares = position[1]

    balances = tuple(sorted((
        ObservedCash(_CASH_LABELS[tag], currency, amount, received)
        for (owner, tag, currency), (amount, received) in book.balances.items()
        if owner == account and tag in _CASH_LABELS and re.fullmatch(r"[A-Z]{3}", currency)
        and currency != "ALL" and amount is not None and amount.is_finite()
    ), key=lambda value: (value.currency, value.label)))
    return RiskObserver("Synchronized", accounts, account, connection.sync_time, shares, balances)
