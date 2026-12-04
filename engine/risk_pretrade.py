"""Manual standard short-put scenarios against verified gross strike exposure."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
import re
from typing import Literal

from engine.risk_expiry import ExpiryCoverage, ExpiryCrowding
from engine.execution import EXECUTION_CONTEXT, broker_conid


ExposureStatus = Literal["Verified", "Verified subtotal", "Unavailable"]
STANDARD_MULTIPLIER = 100


def _supported_amount(amount: Decimal) -> bool:
    if not isinstance(amount, Decimal) or not amount.is_finite():
        return False
    precision = amount.as_tuple()
    return len(precision.digits) + max(precision.exponent, 0) <= 38 and precision.exponent >= -38


@dataclass(frozen=True)
class PutProposal:
    currency: str
    expiry: date
    strike: Decimal
    contracts: int
    underlying_conid: str | None = None
    premium_per_share: Decimal | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.currency, str) or not re.fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("Choose a three-letter native currency.")
        if type(self.expiry) is not date:
            raise ValueError("Choose a valid expiry date.")
        if not _supported_amount(self.strike) or self.strike <= 0:
            raise ValueError("Enter a finite positive strike.")
        if type(self.contracts) is not int or not 0 < self.contracts < 10**38:
            raise ValueError("Enter a positive whole number of contracts.")
        if self.underlying_conid is not None and not broker_conid({"conid": self.underlying_conid}):
            raise ValueError("Choose an exact IBKR underlying conid or leave the underlying unlinked.")
        if self.premium_per_share is not None and (
            not _supported_amount(self.premium_per_share) or self.premium_per_share < 0
        ):
            raise ValueError("Enter a finite nonnegative premium per share or leave it blank.")


@dataclass(frozen=True)
class ExposureComparison:
    """Verified amounts apply to the covered standard-leg scope.

    Verified subtotals retain positive supported balances within a partial scope.
    Unavailable comparisons have no baseline or combined projection. The
    proposal's own increment is available independently of historical evidence.
    """

    status: ExposureStatus
    before: Decimal | None
    added: Decimal
    after: Decimal | None
    share_before: Decimal | None
    share_after: Decimal | None


@dataclass(frozen=True)
class ExpiryReview:
    expiry: date
    exposure: ExposureComparison


@dataclass(frozen=True)
class PretradeReview:
    proposal: PutProposal
    as_of: date
    currency: str
    strike_cash: Decimal
    shares: int
    expected_gross_premium: Decimal | None
    expected_credit_rate: Decimal | None
    coverage: tuple[ExpiryCoverage, ...]
    excluded_count: int
    unknown_count: int
    underlying: ExposureComparison
    portfolio: ExposureComparison
    expiry: ExposureComparison
    expiries: tuple[ExpiryReview, ...]


def _comparison(
    before: Decimal | None,
    added: Decimal,
    portfolio_before: Decimal | None,
    portfolio_after: Decimal | None,
    status: ExposureStatus,
) -> ExposureComparison:
    if (before is None or portfolio_before is None or portfolio_after is None
            or status == "Verified subtotal" and before == 0):
        return ExposureComparison("Unavailable", None, added, None, None, None)
    after = before + added
    return ExposureComparison(
        status, before, added, after,
        before / portfolio_before if portfolio_before > 0 else None,
        after / portfolio_after,
    )


def review_pretrade(exposure: ExpiryCrowding, proposal: PutProposal) -> PretradeReview:
    """Add one hypothetical put to the existing native-currency evidence scope."""
    if proposal.currency != exposure.currency:
        raise ValueError("The proposed put and the existing exposure must use the same currency.")
    if proposal.expiry <= exposure.as_of:
        raise ValueError("Choose an expiry after the end-of-day exposure date.")

    status = "Verified subtotal" if exposure.partial else "Verified"
    before = exposure.total
    with localcontext(EXECUTION_CONTEXT):
        shares = proposal.contracts * STANDARD_MULTIPLIER
        strike_cash = proposal.strike * shares
        portfolio_after = before + strike_cash if before is not None else None
        premium = proposal.premium_per_share * shares if proposal.premium_per_share is not None else None
        current_underlying = (
            sum((position.strike_cash for position in exposure.positions
                 if position.underlying == proposal.underlying_conid), Decimal())
            if proposal.underlying_conid is not None else None
        )
        expiry_totals = {bucket.expiry: bucket.total for bucket in exposure.buckets}
        expiry_totals.setdefault(proposal.expiry, Decimal())
        expiries = tuple(
            ExpiryReview(expiry, _comparison(
                total, strike_cash if expiry == proposal.expiry else Decimal(), before, portfolio_after, status,
            ))
            for expiry, total in sorted(expiry_totals.items())
        )
        proposed_expiry = next(item.exposure for item in expiries if item.expiry == proposal.expiry)
        return PretradeReview(
            proposal=proposal,
            as_of=exposure.as_of,
            currency=exposure.currency,
            strike_cash=strike_cash,
            shares=shares,
            expected_gross_premium=premium,
            expected_credit_rate=premium / strike_cash if premium is not None else None,
            coverage=exposure.coverage,
            excluded_count=exposure.excluded_count,
            unknown_count=exposure.unknown_count,
            underlying=_comparison(current_underlying, strike_cash, before, portfolio_after, status),
            portfolio=_comparison(before, strike_cash, before, portfolio_after, status),
            expiry=proposed_expiry,
            expiries=expiries,
        )
