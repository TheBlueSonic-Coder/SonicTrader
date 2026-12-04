"""Read-only option scenarios over separately dated Flex and IBKR observations."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import TYPE_CHECKING

from engine.execution import EXECUTION_CONTEXT, broker_conid, fraction_decimal
from engine.option_contracts import Contract, nonstandard_deliverable
from engine.options_pnl import Inventory, OptionsPnl
from engine.strategy_options import OptionSlice, option_slices
from engine.strategy_holdings import HoldingLot
from engine.strategy_management import Position
from engine.strategies import Strategies
from repository.ibkr_api import MarketValue, Quote, number, standard_equity_series

if TYPE_CHECKING:
    from engine.ibkr_connection import MarketBatch


@dataclass(frozen=True)
class MarketAnchor:
    option_id: int
    label: str
    contract: Contract | None = None
    account: str = ""
    through: date | None = None
    quantity: Decimal | None = None
    opening_net: Decimal | None = None
    note: str = ""


@dataclass(frozen=True)
class WheelReference:
    underlying_id: int
    label: str
    account: str
    currency: str
    through: date
    shares: Fraction
    break_even: Decimal
    basis_label: str = "Confirmed wheel break-even"


@dataclass(frozen=True)
class MarketSelection:
    """The exact contract and market receipts from a completed quote batch."""

    option: Quote
    underlying: Quote
    generation: int
    requested_mode: int = 3

    def __post_init__(self):
        terms, stock = self.option.contract, self.underlying.contract
        if (terms.kind != "OPT" or stock.kind != "STK" or terms.right not in ("P", "C")
                or stock.con_id <= 0 or terms.con_id <= 0 or terms.underlying_id != stock.con_id
                or terms.currency != stock.currency or _positive(number(terms.strike)) is None):
            raise ValueError("IBKR did not verify the option and its exact stock underlying.")
        if self.requested_mode not in (1, 2, 3, 4):
            raise ValueError("Choose an IBKR market-data mode.")
        try:
            date.fromisoformat(terms.expiry[:8])
        except ValueError:
            raise ValueError("IBKR did not provide a valid option expiration.") from None

    @classmethod
    def from_batch(cls, batch: "MarketBatch", option_id: int, requested_mode: int = 3) -> "MarketSelection":
        if not batch.quotes:
            raise ValueError(batch.message or "IBKR did not return the contract.")
        stock, *options = batch.quotes
        option = next((quote for quote in options if quote.contract.con_id == option_id), None)
        if option is None:
            raise ValueError("IBKR did not return the selected contract in this quote batch.")
        return cls(option, stock, batch.generation, requested_mode)

    @property
    def expiry(self) -> date:
        return date.fromisoformat(self.option.contract.expiry[:8])

    @property
    def strike(self) -> Decimal:
        return Decimal(self.option.contract.strike)

    @property
    def standard(self) -> bool:
        return number(self.option.contract.multiplier) == 100 and _equity_series(self.option, self.underlying)


@dataclass(frozen=True)
class CandidateSummary:
    quote: Quote
    bid: Decimal | None
    ask: Decimal | None
    bid_size: Decimal | None
    ask_size: Decimal | None
    spread: Decimal | None
    spread_percent: Decimal | None
    delta: Decimal | None
    iv: Decimal | None
    gross_credit: Decimal | None = None
    strike_cash: Decimal | None = None
    credit_percent: Decimal | None = None
    break_even: Decimal | None = None
    called_away: Decimal | None = None
    status: str = ""


@dataclass(frozen=True)
class PositionSummary:
    close_cost: Decimal | None = None
    scenario_pnl: Decimal | None = None
    spot: Decimal | None = None
    strike_distance: Decimal | None = None
    status: str = ""
    depth_note: str = ""


def _valid_id(conid: str) -> bool:
    return len(conid) <= 10 and conid.isascii() and conid.isdecimal() and 0 < int(conid) <= 2147483647


def _ordinary(contract: Contract) -> bool:
    return (contract.multiplier == 100 and contract.strike > 0 and contract.put_call in ("P", "C")
            and _valid_id(contract.conid) and _valid_id(contract.underlying))


def _unsupported_part(part: OptionSlice) -> bool:
    return bool(part.opening.adjustment or nonstandard_deliverable(part.opening.event.source.attributes))


def _opening_cash(parts: tuple[OptionSlice, ...], contract: Contract, quantity: Decimal) -> Decimal | None:
    if not parts:
        return None
    if any(part.premium is None or part.issue or part.interval_uncertain or _unsupported_part(part)
           or len(part.exposure) != 1 or part.exposure[0].contract != contract for part in parts):
        return None
    if sum(part.exposure[0].contracts for part in parts) != Fraction(quantity):
        return None
    with localcontext(EXECUTION_CONTEXT):
        return sum((part.premium.net for part in parts), Decimal(0))


def inventory_market_anchor(
    result: OptionsPnl, item: Inventory, label: str, *, today: date,
) -> MarketAnchor | None:
    contract = item.contract
    if not _ordinary(contract) or contract.expiry < today:
        return None
    account = result.accounts[item.account_id]
    if (item.issue or item.through is None or item.through > today or item.position != "Short"
            or not item.quantity or item.quantity <= 0 or item.quantity != item.quantity.to_integral_value()):
        return MarketAnchor(int(contract.conid), label, contract, account, item.through,
                            note="Buyback estimates require a verified short quantity.")
    parts = tuple(
        part for part in option_slices(result, item.through)
        if part.account == item.account_id and part.is_short and part.terminal is None
        and part.opening.event.contract.conid == contract.conid
    )
    if any(_unsupported_part(part) for part in parts):
        return MarketAnchor(int(contract.conid), label, contract, account, item.through,
                            note="The imported position has adjusted contract terms.")
    return MarketAnchor(int(contract.conid), label, contract, account, item.through, item.quantity,
                        _opening_cash(parts, contract, item.quantity))


def strategy_market_anchor(position: Position, analysis: Strategies, *, today: date) -> MarketAnchor | None:
    if position.kind not in ("Written put", "Written call") or len(position.open_legs) != 1:
        return None
    leg = position.open_legs[0]
    contract = leg.contract
    if not _ordinary(contract) or contract.expiry < today:
        return None
    account = analysis.accounts[position.account]
    label = f"{position.instrument} · {contract.strike:f} {'put' if contract.put_call == 'P' else 'call'} · {contract.expiry}"
    anchor = MarketAnchor(int(contract.conid), label, contract, account, leg.end)
    if (position.status != "Open" or leg.side != "Short" or leg.quantity <= 0 or leg.quantity.denominator != 1
            or leg.end > today or leg.end != analysis.coverage.get(position.account)):
        return MarketAnchor(anchor.option_id, label, contract, account, leg.end,
                            note="Buyback estimates require a verified short strategy leg.")
    parts = tuple(
        part for part in analysis.options
        if part.account == position.account and part.is_short and part.terminal is None
        and part.opening.event.source.version_id == leg.opening.source.version_id
    )
    if not parts or any(_unsupported_part(part) for part in parts):
        return MarketAnchor(anchor.option_id, label, contract, account, leg.end,
                            note="The remaining strategy leg has unverified contract terms.")
    quantity = fraction_decimal(leg.quantity)
    return MarketAnchor(anchor.option_id, label, contract, account, leg.end, quantity,
                        _opening_cash(parts, contract, quantity))


def wheel_reference(lot: HoldingLot, account: str, *, today: date) -> WheelReference | None:
    row = lot.row
    basis = lot.wheel_entry
    basis_label = "Confirmed wheel break-even"
    if basis is None:
        basis, basis_label = lot.adjusted_entry, "Put-adjusted entry"
    if (row.issues or row.stock_origin is None or not row.shares or row.shares <= 0
            or row.through is None or row.through > today or basis is None
            or not _valid_id(row.underlying) or broker_conid(row.stock_origin.source.attributes) != row.underlying):
        return None
    return WheelReference(int(row.underlying), row.instrument, account, row.currency, row.through,
                          row.shares, basis, basis_label)


def _current(quote: Quote, label: str, now: float, source: str = "") -> Decimal | None:
    field = quote.current_value(label, source, now)
    return field.value if field is not None else None


def _positive(value: Decimal | None) -> Decimal | None:
    return value if value is not None and value.is_finite() and value > 0 else None


def _equity_series(quote: Quote, underlying: Quote | None) -> bool:
    terms = quote.contract
    if underlying is None or underlying.contract.kind != "STK" or terms.currency != underlying.contract.currency:
        return False
    return standard_equity_series(underlying.contract.symbol, terms.trading_class)


def candidate_summary(quote: Quote, now: float, *, underlying: Quote | None = None) -> CandidateSummary:
    bid = _positive(_current(quote, "Bid", now))
    ask = _positive(_current(quote, "Ask", now))
    ordered = bid is not None and ask is not None and ask >= bid
    spread = ask - bid if ordered else None
    spread_percent = spread * 200 / (ask + bid) if ordered else None
    delta = _current(quote, "Delta", now, "Model")
    iv = _current(quote, "Implied volatility", now, "Model")
    terms = quote.contract
    strike = _positive(number(terms.strike))
    multiplier = number(terms.multiplier)
    fields = (
        quote, bid, ask, _positive(_current(quote, "Bid size", now)),
        _positive(_current(quote, "Ask size", now)), spread, spread_percent, delta, iv,
    )
    if (terms.kind != "OPT" or terms.right not in ("P", "C") or strike is None or multiplier != 100
            or not _equity_series(quote, underlying)):
        return CandidateSummary(*fields, status="Standard 100-share equity option terms required for cash scenarios.")
    if quote.mode not in (1, 3):
        return CandidateSummary(*fields, status="Quote-based scenarios require a confirmed live or delayed streaming feed.")
    if bid is not None and ask is not None and ask < bid:
        return CandidateSummary(*fields, status="Crossed bid and ask. Cash scenarios are unavailable.")
    if bid is None:
        return CandidateSummary(*fields, status="A usable bid is unavailable.")
    status = "Ask unavailable. Bid-side figures use the bid alone." if ask is None else ""
    credit = bid * multiplier
    if terms.right == "P":
        return CandidateSummary(*fields, credit, strike * multiplier, bid * 100 / strike, option_break_even("P", strike, bid),
                                status=status)
    return CandidateSummary(*fields, credit, called_away=option_break_even("C", strike, bid), status=status)


def _matches(anchor: MarketAnchor, quote: Quote, underlying: Quote | None) -> bool:
    contract, terms = anchor.contract, quote.contract
    return bool(
        contract and _ordinary(contract) and _equity_series(quote, underlying)
        and terms.kind == "OPT" and terms.con_id == anchor.option_id == int(contract.conid)
        and underlying.contract.con_id == int(contract.underlying)
        and underlying.contract.currency == terms.currency == contract.currency
        and terms.expiry[:8] == contract.expiry.strftime("%Y%m%d") and terms.right == contract.put_call
        and number(terms.strike) == contract.strike and number(terms.multiplier) == contract.multiplier
    )


def market_clock(selection: MarketSelection, now: float, generation: int) -> float:
    return now if selection.generation == generation else float("inf")


def market_premium(
    selection: MarketSelection, side: str, *, now: float, generation: int,
) -> MarketValue | None:
    """Select a usable quoted side while retaining its receipt for attribution."""
    quote = selection.option
    if side not in ("Bid", "Ask") or quote.mode not in (1, 3) or not selection.standard:
        return None
    now = market_clock(selection, now, generation)
    bid, ask = (_positive(_current(quote, name, now)) for name in ("Bid", "Ask"))
    if bid is not None and ask is not None and bid > ask:
        return None
    value = bid if side == "Bid" else ask
    return quote.current_value(side, "", now) if value is not None else None


def option_break_even(right: str, strike: Decimal, premium: Decimal) -> Decimal:
    """Expiry break-even per share for a short option excluding trading costs."""
    if right not in ("P", "C") or _positive(strike) is None or not premium.is_finite() or premium < 0:
        raise ValueError("Choose a put or call, a positive strike and a nonnegative premium.")
    with localcontext(EXECUTION_CONTEXT):
        return strike - premium if right == "P" else strike + premium


def position_summary(
    anchor: MarketAnchor, candidate: CandidateSummary, underlying: Quote | None, now: float,
) -> PositionSummary:
    """Apply the quoted ask to an observed quantity as a what-if scenario."""
    quote = candidate.quote
    if anchor.contract is None:
        return PositionSummary()
    if not _matches(anchor, quote, underlying):
        return PositionSummary(status="Gateway contract terms differ from the imported evidence.")
    spot = None
    stock_bid = _positive(_current(underlying, "Bid", now))
    stock_ask = _positive(_current(underlying, "Ask", now))
    if quote.mode in (1, 3) and underlying.mode == quote.mode and stock_bid and stock_ask and stock_ask >= stock_bid:
        spot = (stock_bid + stock_ask) / 2
    distance = spot - anchor.contract.strike if spot is not None else None
    details = {"spot": spot, "strike_distance": distance}

    if (anchor.note or anchor.through is None or not anchor.quantity or anchor.quantity <= 0
            or anchor.quantity != anchor.quantity.to_integral_value()):
        return PositionSummary(**details, status=anchor.note or "A verified dated short quantity is unavailable.")
    if quote.mode not in (1, 3) or candidate.ask is None:
        return PositionSummary(**details, status="A usable ask on a confirmed streaming feed is unavailable.")
    if candidate.bid is not None and candidate.ask < candidate.bid:
        return PositionSummary(**details, status="Crossed bid and ask. Buyback estimate unavailable.")
    cost = candidate.ask * anchor.contract.multiplier * anchor.quantity
    pnl = anchor.opening_net - cost if anchor.opening_net is not None else None
    status = "Remaining opening credit unavailable." if pnl is None else ""
    if candidate.bid is None:
        status = f"Ask-only quote. {status}".strip()
    depth = ""
    if candidate.ask_size is None:
        depth = "Ask size unavailable. Cost applies the displayed ask to every observed contract."
    elif candidate.ask_size < anchor.quantity:
        depth = "Observed quantity exceeds displayed ask size. Cost applies that ask to every observed contract."
    return PositionSummary(cost, pnl, **details, status=status, depth_note=depth)


def wheel_gap(wheel: WheelReference, candidate: CandidateSummary, underlying: Quote | None) -> Decimal | None:
    if (candidate.called_away is None or underlying is None or underlying.contract.con_id != wheel.underlying_id
            or candidate.quote.contract.currency != wheel.currency):
        return None
    return candidate.called_away - wheel.break_even
