"""Common parsing and signed execution cash for performance replay."""

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Context, Decimal, localcontext
from fractions import Fraction
import re

from engine.broker_activity import broker_day
from repository.sonictax_snapshot import Occurrence, StatementRef


EXECUTION_CONTEXT = Context(prec=120)
_DECIMAL = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
_TIMESTAMP = re.compile(
    r"(?:\d{1,2}-[A-Za-z]{3}-(?:\d{4}|\d{2})|\d{4}-\d{2}-\d{2}|\d{8})"
    r"(?:[ ;T]?(\d{2}:\d{2}:\d{2})|[ ;T](\d{6}))"
)
_ZERO = Decimal(0)


@dataclass(frozen=True)
class Issue:
    moment: datetime
    status: str
    reason: str
    sources: tuple[Occurrence | StatementRef, ...] = ()


@dataclass(frozen=True)
class Cash:
    gross: Decimal = _ZERO
    commission: Decimal = _ZERO
    taxes: Decimal = _ZERO

    def __add__(self, other: "Cash") -> "Cash":
        with localcontext(EXECUTION_CONTEXT):
            return Cash(self.gross + other.gross, self.commission + other.commission, self.taxes + other.taxes)

    @property
    def direct_costs(self) -> Decimal:
        with localcontext(EXECUTION_CONTEXT):
            return -(self.commission + self.taxes)

    @property
    def net(self) -> Decimal:
        with localcontext(EXECUTION_CONTEXT):
            return self.gross + self.commission + self.taxes

    def portion(self, before: Decimal, after: Decimal, total: Decimal) -> "Cash":
        # Allocate rounded cumulative cash, with the exact source amount at
        # full consumption. Differences telescope across partial fills.
        def allocate(value: Decimal) -> Decimal:
            unit = Decimal(1).scaleb(min(value.as_tuple().exponent, -18))
            start = (value * before / total).quantize(unit) if before else _ZERO
            end = value if after == total else (value * after / total).quantize(unit)
            return end - start
        return Cash(allocate(self.gross), allocate(self.commission), allocate(self.taxes))

    def share_portion(self, before: Fraction, after: Fraction, total: Fraction) -> "Cash":
        if before == 0 and after == total:
            return self
        return self.portion(fraction_decimal(before), fraction_decimal(after), fraction_decimal(total))


def fraction_decimal(value: Fraction) -> Decimal:
    with localcontext(EXECUTION_CONTEXT):
        return Decimal(value.numerator) / Decimal(value.denominator)


def per_share(amount: Decimal | None, shares: Fraction) -> Decimal | None:
    if amount is None or not shares:
        return None
    with localcontext(EXECUTION_CONTEXT):
        return amount / fraction_decimal(shares)


def broker_number(value: object) -> Decimal:
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise ValueError("Missing or invalid execution quantity, price or cash field.")
    number = Decimal(value)
    if len(number.as_tuple().digits) > 38 or number.as_tuple().exponent < -38:
        raise ValueError("Execution decimal exceeds supported precision.")
    return number


def trade_moment(attributes: dict) -> datetime | None:
    day = broker_day(attributes.get("tradeDate"))
    raw = attributes.get("dateTime")
    if day is None or broker_day(raw) != day:
        return None
    stamp = _TIMESTAMP.fullmatch(raw.strip())
    if stamp is None:
        return None
    clock = (stamp[1] or stamp[2]).replace(":", "")
    try:
        return datetime.combine(day, time(int(clock[:2]), int(clock[2:4]), int(clock[4:])))
    except ValueError:
        return None


def broker_conid(attributes: dict) -> str:
    conid = attributes.get("conid")
    return conid if isinstance(conid, str) and conid.isascii() and conid.isdecimal() and conid.strip("0") else ""


def event_day(kind: str, attributes: dict) -> date | None:
    return broker_day(attributes.get("tradeDate" if kind == "trade" else "dateTime"))
