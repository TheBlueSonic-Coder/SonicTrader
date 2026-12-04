from datetime import date
from decimal import Decimal

import pytest

from engine.risk_expiry import expiry_crowding
from engine.risk_pretrade import PutProposal, review_pretrade
from engine.risk_pretrade_context import resolve_underlying
from engine.risk_holdings import load_pretrade_holdings, pretrade_holdings
from engine.options_pnl import replay_options_pnl
from repository.sonictax_snapshot import read_history
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, THURSDAY, database, day, statement, trade


def test_exact_dated_underlying_resolution_rejects_ambiguous_tickers(database):
    statement(database, trades=[
        trade("first", "2026-01-05", "1", "20", symbol="MATCH", conid="123"),
        trade("second", "2026-01-12", "1", "21", symbol="MATCH", conid="234"),
    ])
    history = read_history(database)
    early = date(2026, 1, 6)
    late = date(2026, 1, 16)
    assert resolve_underlying(history, early, "match").conid == "123"
    assert resolve_underlying(history, early, "234").conid is None
    assert "ambiguous" in resolve_underlying(history, late, "MATCH").reason
    assert resolve_underlying(history, late, "IBKR 234").label == "MATCH · IBKR 234"
    assert resolve_underlying(history, late, "OTHER").conid is None
    with pytest.raises(ValueError):
        resolve_underlying(history, late, " ")


def test_combines_dated_put_exposure_and_assigned_share_context(database, tmp_path):
    currency = {"currency": "GBP", "ibCommissionCurrency": "GBP"}
    put = {"put_call": "P", "commission": "0", **currency}
    statement(database, trades=[
        option("assigned-open", MONDAY, "-1", "1.25", strike="60", underlying="100", underlyingSymbol="EMBER", **put),
        option("assignment", THURSDAY, "1", "0", strike="60", underlying="100", underlyingSymbol="EMBER",
               event="Assignment", positionActionID="verified-delivery", **put),
        trade("delivered-stock", THURSDAY, "100", "60", conid="100", symbol="EMBER", currency="GBP",
              transactionType="BookTrade", notes="A", positionActionID="verified-delivery"),
        option("ember-open", MONDAY, "-1", "1.60", conid="501", strike="60", underlying="100",
               underlyingSymbol="EMBER", **put),
        option("other-open", MONDAY, "-1", "1.50", conid="502", strike="40", underlying="200",
               underlyingSymbol="OTHER", **put),
    ])
    as_of = day(FRIDAY)
    history = read_history(database)
    identity = resolve_underlying(history, as_of, "EMBER")
    proposal = PutProposal("GBP", day(NEXT_FRIDAY), Decimal(32), 3, identity.conid, Decimal("1.50"))
    exposure = expiry_crowding(replay_options_pnl(*history, as_of=as_of), as_of=as_of, currency="GBP",
                               statements=history[1])
    review = review_pretrade(exposure, proposal)
    holdings = pretrade_holdings(
        load_pretrade_holdings(history=history, ownership_path=tmp_path / "user.sqlite", as_of=as_of),
        underlying=identity.conid, currency="GBP",
    )

    assert (holdings.long_shares, holdings.short_shares, holdings.assigned_shares) == (100, 0, 100)
    assert (review.portfolio.before, review.portfolio.after, review.underlying.before) == (10_000, 19_600, 6_000)
    assert review.expected_gross_premium == 450
