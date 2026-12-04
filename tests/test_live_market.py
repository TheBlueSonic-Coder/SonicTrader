from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from fractions import Fraction
from types import SimpleNamespace

import pytest

from engine.ibkr_connection import BrokerConnection, MarketBatch
from engine.live_market import (
    MarketAnchor, MarketSelection, WheelReference, candidate_summary, inventory_market_anchor,
    market_clock, market_premium, option_break_even, position_summary,
    strategy_market_anchor, wheel_gap, wheel_reference,
)
from engine.option_contracts import Contract
from engine.options_pnl import load_options_pnl
from engine.risk_workspace import RiskWorkspace
from engine.strategy_holdings import HoldingLot
from engine.strategy_management import load_management
from repository.ibkr_api import AccountBook, IBKRAdapter, Instrument, MarketValue, Quote
from repository.sonictax_snapshot import read_history
from ui.live_market import _quote_caption, expired_price_receipts
from ui.risk_exposure import PretradeDraft
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, THURSDAY, database, day, statement


D = Decimal
NOW = 1000.0
RECEIVED = datetime(2026, 1, 9, 16, 0, tzinfo=timezone.utc)
CUTOFF = day(FRIDAY)
EXPIRY = day(NEXT_FRIDAY)
CONTRACT = Contract("500", "100", "P", D("50"), EXPIRY, D(100), "USD")


def _put(mode=1, **terms):
    base = Instrument(500, "OPT", "SAMPLE PUT", "USD", EXPIRY.strftime("%Y%m%d"), "P", "50", "100", "SAMPLE")
    return Quote(replace(base, **terms), mode=mode)


def _stock(mode=1):
    quote = Quote(Instrument(100, "STK", "SAMPLE", "USD", "", "", "", "", "SAMPLE"), mode=mode)
    _obs(quote, "Bid", "53")
    _obs(quote, "Ask", "53.10")
    return quote


def _obs(quote, label, value, *, age=0, source="", delayed=None):
    quote.values[label, source] = MarketValue(
        D(value) if value is not None else None, RECEIVED, NOW - age, quote.generation,
        quote.mode in (3, 4) if delayed is None else delayed,
    )


def _anchor(**updates):
    base = MarketAnchor(500, "SAMPLE", CONTRACT, "Imported account", CUTOFF, D(2), D("398"))
    return replace(base, **updates)


def test_expired_prices_keep_receipts_for_display_only():
    quote = _put()
    _obs(quote, "Bid", ".80")
    _obs(quote, "Ask", ".90")

    assert expired_price_receipts(quote, NOW + 59.99) == []
    assert expired_price_receipts(quote, NOW + 60) == [
        ("Bid", quote.values["Bid", ""]), ("Ask", quote.values["Ask", ""]),
    ]
    assert quote.current_value("Bid", "", NOW + 60) is None
    assert expired_price_receipts(quote, float("inf")) == []

    _obs(quote, "Ask", ".90", delayed=True)
    assert expired_price_receipts(quote, NOW + 60) == [("Bid", quote.values["Bid", ""])]
    quote.invalidate()
    assert expired_price_receipts(quote, NOW + 60) == []


def test_failed_refresh_withholds_even_a_recent_quote_and_preserves_manual_draft():
    option = _put(underlying_id=100)
    _obs(option, "Bid", ".80")
    _obs(option, "Ask", ".90")
    selection = MarketSelection(option, _stock(), 0)
    draft = PretradeDraft(selection=selection)
    draft.field_values("premium", "USD")["premium"] = "0.25"
    draft.last_quote_prices = (("Bid", option.values["Bid", ""]),)
    assert draft.quoted_premium("Bid", currency="USD", now=NOW, generation=0).value == D(".80")

    draft.quote_refresh_error = "Request timed out"
    assert draft.quoted_premium("Bid", currency="USD", now=NOW, generation=0) is None
    assert draft.last_quote_prices[0][1].value == D(".80")
    assert draft.field_values("premium", "USD")["premium"] == "0.25"
    assert draft.selection is selection


def test_put_comparison_uses_bid_and_gross_strike_cash():
    quote, stock = _put(), _stock()
    _obs(quote, "Bid", ".80")
    _obs(quote, "Ask", "1.20")
    _obs(quote, "Bid size", 14)
    _obs(quote, "Delta", "-.18", source="Model")
    _obs(quote, "Implied volatility", ".31", source="Model")
    result = candidate_summary(quote, NOW, underlying=stock)
    assert (result.bid, result.ask, result.bid_size, result.ask_size) == (D(".80"), D("1.20"), 14, None)
    assert (result.gross_credit, result.strike_cash, result.credit_percent, result.break_even) == (
        80, 5000, D("1.60"), D("49.20"),
    )
    assert (result.spread, result.spread_percent, result.delta, result.iv) == (D(".40"), 40, D("-.18"), D(".31"))


@pytest.mark.parametrize("mode", [None, 2, 4])
def test_unconfirmed_and_frozen_receipts_do_not_produce_cash_scenarios(mode):
    quote, stock = _put(mode), _stock(mode)
    _obs(quote, "Bid", ".70")
    _obs(quote, "Ask", ".75")
    result = candidate_summary(quote, NOW, underlying=stock)
    assert result.ask == D(".75") and result.gross_credit is None
    assert position_summary(_anchor(), result, stock, NOW).close_cost is None


def test_incomplete_quote_keeps_valid_side_with_no_invented_greeks():
    quote, stock = _put(mode=3), _stock(mode=3)
    _obs(quote, "Ask", ".75")
    _obs(quote, "Ask size", 1)
    _obs(quote, "Bid", ".70", age=60)
    result = candidate_summary(quote, NOW, underlying=stock)
    assert result.bid is result.spread is result.delta is result.iv is result.gross_credit is None
    check = position_summary(_anchor(), result, stock, NOW)
    assert (check.close_cost, check.scenario_pnl, check.spot, check.strike_distance) == (150, 248, D("53.05"), D("3.05"))
    assert "Ask-only" in check.status and "exceeds displayed ask size" in check.depth_note


def test_crossed_missing_and_incompatible_feeds_reduce_available_calculations():
    quote, stock = _put(), _stock()
    _obs(quote, "Bid", ".80")
    _obs(quote, "Ask", ".75")
    result = candidate_summary(quote, NOW, underlying=stock)
    assert result.spread is result.gross_credit is None
    assert position_summary(_anchor(), result, stock, NOW).close_cost is None

    _obs(quote, "Ask", ".90", delayed=True)
    result = candidate_summary(quote, NOW, underlying=stock)
    assert result.ask is result.spread is None and result.gross_credit == 80
    assert position_summary(_anchor(), result, stock, NOW).close_cost is None

    _obs(quote, "Ask", ".90")
    stock.mode = 3
    result = candidate_summary(quote, NOW, underlying=stock)
    assert position_summary(_anchor(), result, stock, NOW).spot is None
    quote.invalidate()
    stale = candidate_summary(quote, NOW, underlying=stock)
    assert stale.bid is stale.ask is stale.gross_credit is None


@pytest.mark.parametrize("terms", [
    {"trading_class": "SAMPLE1"}, {"multiplier": "50"}, {"strike": "51"}, {"right": "C"}, {"currency": "CAD"},
    {"expiry": "20260320"}, {"con_id": 501},
])
def test_close_estimate_rejects_nonstandard_or_mismatched_terms(terms):
    quote, stock = _put(**terms), _stock()
    _obs(quote, "Ask", ".75")
    result = candidate_summary(quote, NOW, underlying=stock)
    assert position_summary(_anchor(), result, stock, NOW).close_cost is None


def test_partial_close_uses_remaining_fifo_cash_and_ignores_paper_book(database, tmp_path):
    statement(database, end=FRIDAY, trades=[
        option("open", MONDAY, "-3", "2", strike="50", put_call="P", commission="-3"),
        option("partial", THURSDAY, "1", ".60", strike="50", put_call="P", event="Close"),
    ])
    options = load_options_pnl(database, as_of=CUTOFF)
    item, = options.inventory
    anchor = inventory_market_anchor(options, item, "SAMPLE", today=CUTOFF)
    management = load_management(history=read_history(database), as_of=CUTOFF, ownership_path=tmp_path / "user.sqlite")
    position, = management.positions
    strategy = strategy_market_anchor(position, management.analysis, today=CUTOFF)
    assert anchor.quantity == strategy.quantity == 2
    assert anchor.opening_net == strategy.opening_net == 398

    paper = AccountBook(accounts=("DU-SIMULATED",))
    quote, stock = _put(), _stock()
    paper.positions["DU-SIMULATED", 500] = (quote.contract, D("-999"), RECEIVED)
    paper.balances["DU-SIMULATED", "AvailableFunds", "USD"] = (D("1000000"), RECEIVED)
    _obs(quote, "Ask", ".75")
    result = candidate_summary(quote, NOW, underlying=stock)
    assert (position_summary(anchor, result, stock, NOW).close_cost,
            position_summary(anchor, result, stock, NOW).scenario_pnl) == (150, 248)
    assert anchor.account not in paper.accounts
    assert position_summary(_anchor(quantity=None), result, stock, NOW).close_cost is None


@pytest.mark.parametrize("opening_fields,allowed", [
    ({"netCash": "999"}, True),
    ({"deliverable": "cash and shares"}, False),
])
def test_unverified_cash_or_deliverable_degrades_independently(database, opening_fields, allowed):
    statement(database, end=FRIDAY, trades=[
        option("open", MONDAY, "-1", "2", strike="50", put_call="P", **opening_fields),
    ])
    options = load_options_pnl(database, as_of=CUTOFF)
    item, = options.inventory
    anchor = inventory_market_anchor(options, item, "SAMPLE", today=CUTOFF)
    assert anchor.opening_net is None
    quote, stock = _put(), _stock()
    _obs(quote, "Ask", ".75")
    result = position_summary(anchor, candidate_summary(quote, NOW, underlying=stock), stock, NOW)
    assert result.scenario_pnl is None
    assert result.close_cost == (75 if allowed else None)
    assert inventory_market_anchor(options, item, "SAMPLE", today=date(2030, 1, 1)) is None


def test_call_comparison_preserves_wheel_gap_sign_and_requires_exact_stock_and_currency():
    quote, stock = _put(right="C", strike="52"), _stock()
    _obs(quote, "Bid", ".40")
    _obs(quote, "Ask", ".60")
    result = candidate_summary(quote, NOW, underlying=stock)
    wheel = WheelReference(100, "SAMPLE", "Imported", "USD", CUTOFF, Fraction(200), D("53.10"))
    assert (result.called_away, result.gross_credit) == (D("52.40"), 40)
    assert wheel_gap(wheel, result, stock) == D("-.70")
    assert wheel_gap(replace(wheel, underlying_id=101), result, stock) is None
    assert wheel_gap(replace(wheel, currency="GBP"), result, stock) is None
    assert wheel_gap(wheel, candidate_summary(_put(), NOW, underlying=stock), stock) is None



@pytest.mark.parametrize("confirmed_call, basis, label", [
    (None, "53.50", "Put-adjusted entry"),
    (D(80), "53.10", "Confirmed wheel break-even"),
])
def test_wheel_reference_uses_verified_lot_and_discloses_its_basis(confirmed_call, basis, label):
    origin = SimpleNamespace(source=SimpleNamespace(attributes={"conid": "100"}))
    row = SimpleNamespace(
        issues=(), shares=Fraction(200), stock_cost=D(11000), through=CUTOFF,
        underlying="100", instrument="SAMPLE", currency="USD", stock_origin=origin,
    )
    lot = HoldingLot(row, D(300), confirmed_call)
    assert wheel_reference(lot, "Imported", today=CUTOFF) == WheelReference(
        100, "SAMPLE", "Imported", "USD", CUTOFF, Fraction(200), D(basis), label,
    )
    assert wheel_reference(HoldingLot(row, None), "Imported", today=CUTOFF) is None
    origin.source.attributes["conid"] = "101"
    assert wheel_reference(lot, "Imported", today=CUTOFF) is None


def test_risk_transfer_consumes_only_the_chosen_contract_in_memory(monkeypatch):
    from ui import market_handoff

    monkeypatch.setattr(market_handoff, "_pending", {})
    stock = _stock()
    anchor = _put(underlying_id=100)
    candidate = _put(con_id=502, strike="52", underlying_id=100)
    selection = MarketSelection.from_batch(MarketBatch((stock, anchor, candidate), generation=8), 502)
    assert selection.option is candidate and selection.underlying is stock and selection.standard
    opaque = market_handoff._store(selection, 1)
    assert len(opaque) == 32 and opaque.isascii()
    assert market_handoff._take(opaque, 2) == selection
    assert market_handoff._take(opaque, 3) is None
    expiring = market_handoff._store(selection, 10)
    assert market_handoff._take(expiring, 131) is None
    with pytest.raises(ValueError, match="selected contract"):
        MarketSelection.from_batch(MarketBatch((stock, anchor)), 502)
    with pytest.raises(ValueError, match="exact stock"):
        MarketSelection(_put(underlying_id=101), stock, 1)


@pytest.mark.parametrize("right,expected", [("P", "48.80"), ("C", "51.20")])
def test_option_break_even_uses_the_investors_selected_premium(right, expected):
    option = _put(right=right, underlying_id=100)
    _obs(option, "Bid", ".80")
    _obs(option, "Ask", "1.20")
    selection = MarketSelection(option, _stock(), 1)
    receipt = market_premium(selection, "Ask", now=NOW, generation=1)
    assert receipt.value == D("1.20") and receipt.received == RECEIVED
    assert option_break_even(right, selection.strike, receipt.value) == D(expected)
    assert market_premium(selection, "Bid", now=NOW, generation=1).value == D(".80")


@pytest.mark.parametrize("defect", ["old", "session changed", "frozen", "crossed", "mode mismatch", "nonstandard"])
def test_unusable_receipts_are_never_reused_as_risk_premium(defect):
    option = _put(mode=2 if defect == "frozen" else 1, underlying_id=100,
                  multiplier="50" if defect == "nonstandard" else "100")
    _obs(option, "Ask", ".75", age=60 if defect == "old" else 0, delayed=defect == "mode mismatch")
    if defect == "crossed":
        _obs(option, "Bid", ".80")
    selection = MarketSelection(option, _stock(), 1)
    generation = 2 if defect == "session changed" else 1
    assert market_premium(selection, "Ask", now=NOW, generation=generation) is None


def test_manual_risk_prices_keep_their_original_currency_and_contract():
    draft = PretradeDraft()
    draft.field_values("strike", "USD")["strike"] = "51"
    draft.field_values("premium", "USD")["premium"] = ".40"
    assert "premium" not in draft.field_values("premium", "CAD")
    assert "strike" not in draft.field_values("strike", "CAD")

    stock = _stock()
    first = MarketSelection(_put(underlying_id=100), stock, 1)
    other = MarketSelection(_put(underlying_id=100, con_id=501, strike="51"), stock, 1)
    draft.selection = first
    assert "premium" not in draft.field_values("premium", "USD")
    draft.field_values("premium", "USD")["premium"] = ".82"
    draft.selection = other
    assert "premium" not in draft.field_values("premium", "USD")
    draft.selection = first
    assert draft.field_values("premium", "USD")["premium"] == ".82"
    draft.selection = None
    assert draft.field_values("premium", "USD")["premium"] == ".40"


@pytest.mark.parametrize("request_id", [7, -1])
def test_competing_session_withdraws_prior_risk_quote_and_keeps_manual_review(database, tmp_path, request_id):
    prior_stock = _stock()
    prior_option = _put(underlying_id=100)
    _obs(prior_option, "Bid", ".80")
    _obs(prior_option, "Ask", ".90")
    session = BrokerConnection()
    session.state = "Connected"
    selection = MarketSelection(prior_option, prior_stock, session.market_generation)
    assert market_premium(selection, "Bid", now=NOW, generation=session.market_generation).value == D(".80")
    assert _quote_caption(prior_option, NOW).startswith("Real-time")

    # The denial can name another request or arrive without a request ID.
    active_stock = _stock()
    active_option = _put(con_id=501, strike="52", underlying_id=100)
    _obs(active_option, "Bid", "1.20")
    adapter = object.__new__(IBKRAdapter)
    adapter.streams = {7: active_option, 8: active_stock}
    adapter.on_notice = lambda code, text: session._notice(session._generation, code, text)
    session._adapter = adapter
    session._batch_quotes = (active_stock, active_option)
    adapter._error(request_id, 10197, "No market data during competing session", None)

    assert session.can_test and session.connection_status == "Connected"
    assert market_premium(selection, "Bid", now=NOW, generation=session.market_generation) is None
    stale_now = market_clock(selection, NOW, session.market_generation)
    assert candidate_summary(prior_option, stale_now, underlying=prior_stock).bid is None
    assert _quote_caption(prior_option, stale_now).startswith("Stale prices")
    batch = session._market_batch_result(session._batch_quotes, "", selection.generation)
    assert batch.status == "Unavailable" and "competing market-data session" in batch.message
    assert all(quote.current_value("Bid", "", NOW) is None for quote in batch.quotes)
    assert all(_quote_caption(quote, NOW) == "Prices unavailable · Competing IBKR session" for quote in batch.quotes)

    statement(database, end=FRIDAY, trades=[
        option("open", MONDAY, "-2", "2", strike="50", put_call="P"),
    ])
    workspace = RiskWorkspace(history=read_history(database), ownership_path=tmp_path / "user.sqlite")
    proposal, _, _ = workspace.pretrade(CUTOFF, "USD", "100", EXPIRY, D("50"), 1, D(".40"), selection)
    assert proposal.expected_gross_premium == D("40")
    assert proposal.portfolio.before == D("10000") and proposal.portfolio.after == D("15000")
