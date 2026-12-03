"""Broker option events and bounded continuity across adjusted terms."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from itertools import groupby
import re

from engine.broker_activity import broker_day
from engine.execution import Cash, broker_conid, broker_number, trade_moment
from repository.sonictax_snapshot import BrokerTransaction, SourceVersion


@dataclass(frozen=True)
class Contract:
    conid: str
    underlying: str
    put_call: str
    strike: Decimal
    expiry: date
    multiplier: Decimal
    currency: str


@dataclass(frozen=True)
class OptionEvent:
    transaction: BrokerTransaction
    source: SourceVersion
    contract: Contract
    moment: datetime
    kind: str
    position: str
    signed_quantity: Decimal
    cash: Cash | None
    cash_problem: str = ""

    @property
    def quantity(self) -> Decimal:
        return self.signed_quantity.copy_abs()


@dataclass(frozen=True)
class Adjustment:
    name: str
    effective: date
    before: Contract
    after: Contract
    ratio: Fraction
    evidence: tuple[SourceVersion, ...]

    def quantity(self, event: OptionEvent) -> Decimal:
        if self.ratio == 1 or event.moment.date() < self.effective:
            return event.quantity
        value = Fraction(event.quantity) / self.ratio
        return Decimal(value.numerator) / Decimal(value.denominator)


EVENT_MARKERS = {"Ep": "Expiry", "A": "Assignment", "Ex": "Exercise"}


def nonstandard_deliverable(attrs: dict) -> bool:
    return (
        any(attrs.get(field) for field in ("deliverable", "deliverables", "deliveryType", "adjustmentDescription"))
        or attrs.get("principalAdjustFactor") not in (None, "", "1", "1.0")
        or attrs.get("subCategory") not in (None, "", "C", "P")
    )


def _contract(attrs: dict) -> Contract:
    conid = broker_conid(attrs)
    underlying = broker_conid({"conid": attrs.get("underlyingConid")})
    put_call, currency = attrs.get("putCall"), attrs.get("currency")
    expiry = broker_day(attrs.get("expiry"))
    strike, multiplier = (broker_number(attrs.get(field)) for field in ("strike", "multiplier"))
    if (not conid or not underlying or put_call not in ("P", "C") or not expiry
            or not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency)
            or strike < 0 or multiplier <= 0):
        raise ValueError("Option contract terms are missing or invalid.")
    return Contract(conid, underlying, put_call, strike, expiry, multiplier, currency)


def _cash(attrs: dict, contract: Contract, quantity: Decimal, kind: str) -> Cash:
    if attrs.get("ibCommissionCurrency") != contract.currency:
        raise ValueError("Option and commission currencies differ or the commission currency is missing.")
    price, proceeds, commission, tax, net = (
        broker_number(attrs.get(field)) for field in ("tradePrice", "proceeds", "ibCommission", "taxes", "netCash")
    )
    cash = Cash(proceeds, commission, tax)
    if price < 0 or proceeds != -quantity * price * contract.multiplier or net != cash.net:
        raise ValueError("Option proceeds or net cash do not reconcile to price, quantity, multiplier and direct costs.")
    if kind in EVENT_MARKERS.values() and cash != Cash():
        raise ValueError("The option event requires explicit zero cash, commission and transaction tax.")
    return cash


def normalise_option(transaction: BrokerTransaction, source: SourceVersion) -> OptionEvent:
    attrs = source.attributes
    if attrs.get("assetCategory") != "OPT":
        raise ValueError("The source is outside the supported option asset category.")
    moment = trade_moment(attrs)
    if moment is None:
        raise ValueError("The option execution date or time is missing or inconsistent.")
    contract = _contract(attrs)
    quantity = broker_number(attrs.get("quantity"))
    side = attrs.get("buySell")
    if side not in ("BUY", "SELL") or not quantity or (quantity > 0) != (side == "BUY"):
        raise ValueError("Option quantity and execution side disagree.")

    transaction_type, open_close, marker = (attrs.get(field) for field in ("transactionType", "openCloseIndicator", "notes"))
    if transaction_type == "ExchTrade" and open_close in ("O", "C") and marker in (None, "", "P", "SL"):
        kind = "Open" if open_close == "O" else "Close"
    elif transaction_type == "BookTrade" and open_close == "C" and marker in EVENT_MARKERS:
        kind = EVENT_MARKERS[marker]
        if (kind == "Assignment" and side != "BUY") or (kind == "Exercise" and side != "SELL"):
            raise ValueError("The assignment or exercise has an inconsistent option side.")
    else:
        raise ValueError("The option transaction type, notes or open/close markers are unsupported.")
    if moment.date() > contract.expiry or (kind == "Expiry" and moment.date() != contract.expiry):
        raise ValueError("The option event date conflicts with the reported contract expiry.")
    long = (side == "BUY") == (kind == "Open")
    try:
        cash = _cash(attrs, contract, quantity, kind)
    except ValueError as exc:
        return OptionEvent(transaction, source, contract, moment, kind, "Long" if long else "Short", quantity, None, str(exc))
    return OptionEvent(transaction, source, contract, moment, kind, "Long" if long else "Short", quantity, cash)


def _ordered(events: list[OptionEvent]) -> bool:
    for _, group in groupby(events, key=lambda event: event.moment):
        by_side = defaultdict(set)
        for event in group:
            by_side[event.position].add(event.kind == "Open")
        if any(len(kinds) > 1 for kinds in by_side.values()):
            return False
    return True


def _balances(events: list[OptionEvent], adjustment: Adjustment | None = None) -> dict[str, Decimal] | None:
    balances = defaultdict(Decimal)
    for event in events:
        quantity = adjustment.quantity(event) if adjustment else event.quantity
        balances[event.position] += quantity if event.kind == "Open" else -quantity
        if balances[event.position] < 0:
            return None
    return balances


def _split(events: list[OptionEvent], action: SourceVersion) -> Adjustment | None:
    attrs = action.attributes
    text = f"{attrs.get('description', '')} {attrs.get('actionDescription', '')}"
    terms = {(int(a), int(b)) for a, b in re.findall(r"\bSPLIT\s+(\d{1,9})\s+FOR\s+(\d{1,9})\b", text.upper())}
    day = broker_day(attrs.get("dateTime"))
    if attrs.get("type") not in ("FS", "RS") or len(terms) != 1 or day is None:
        return None
    numerator, denominator = terms.pop()
    if not numerator or not denominator or numerator == denominator:
        return None
    ratio = Fraction(numerator, denominator)
    before = [e for e in events if e.moment.date() < day]
    after = [e for e in events if e.moment.date() > day]
    if not before or not after or len(before) + len(after) != len(events):
        return None
    old, new = before[0].contract, after[0].contract
    if (any(e.contract != old for e in before) or any(e.contract != new for e in after)
            or replace(new, strike=old.strike) != old or Fraction(new.strike) * ratio != Fraction(old.strike)):
        return None
    signed = sum((Fraction(e.signed_quantity) for e in before), Fraction(0))
    try:
        if (not signed or Fraction(broker_number(attrs.get("quantity"))) != signed * (ratio - 1)
                or any(broker_number(attrs.get(field)) for field in ("amount", "proceeds", "value"))):
            return None
    except ValueError:
        return None
    for event in after:
        denominator = (Fraction(event.quantity) / ratio).denominator
        for factor in (2, 5):
            while denominator % factor == 0:
                denominator //= factor
        if denominator != 1:
            return None
    result = Adjustment("Broker split", day, old, new, ratio, (action, *(e.source for e in events)))
    return result if _balances(events, result) is not None else None


def resolve_adjustment(events: list[OptionEvent], actions: tuple[SourceVersion, ...]) -> Adjustment | None:
    if len(events) < 2 or not _ordered(events) or len(actions) > 1:
        return None
    attributes = [event.source.attributes for event in events]
    security_ids = {attrs["underlyingSecurityID"] for attrs in attributes if attrs.get("underlyingSecurityID")}
    if any(nonstandard_deliverable(attrs) for attrs in attributes) or len(security_ids) > 1:
        return None
    if actions:
        return _split(events, actions[0])

    old = events[0].contract
    before = [e for e in events if e.contract == old]
    after = [e for e in events if e.contract != old]
    if not after or len({e.position for e in events}) != 1:
        return None
    new, day = after[0].contract, after[0].moment.date()
    if before[-1].moment.date() >= day or any(e.contract != new for e in after):
        return None
    if replace(new, strike=old.strike) == old:
        name, kinds = "Strike continuity", {"Open", "Close"}
    elif replace(new, underlying=old.underlying) == old:
        name, kinds = "Underlying ID continuity", {"Open", "Close", "Expiry"}
    else:
        return None
    carried, ending = _balances(before), _balances(events)
    if (any(event.kind not in kinds for event in events) or not carried or not any(carried.values())
            or ending is None or any(ending.values())):
        return None
    return Adjustment(name, day, old, new, Fraction(1), tuple(e.source for e in events))
