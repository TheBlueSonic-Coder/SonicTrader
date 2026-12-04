from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from engine.broker_sources import BrokerSources, SourceError
from engine.live_market import MarketSelection
from engine.risk_holdings import share_exposure
from engine.risk_workspace import RiskWorkspace
from engine.statement_coverage import DateRange, verified_account_closures
from repository.ibkr_api import Instrument, Quote
from repository.sonictax_snapshot import read_history
from test_equity_movements import _confirm, _legs
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, day, statement, trade


def test_all_risk_views_share_dated_inputs_without_changing_existing_evidence(database, tmp_path):
    statement(database, trades=[
        option("a", "2026-01-05", "-1", "2", conid="501", underlying="100", put_call="P",
               strike="50", expiry="2026-01-09", ibOrderID="first", underlyingSymbol="DEMO"),
        option("a-close", "2026-01-06", "1", "1", conid="501", underlying="100", put_call="P",
               strike="50", expiry="2026-01-09", event="Close"),
        option("b", "2026-01-12", "-2", "2", conid="502", underlying="100", put_call="P",
               strike="30", expiry="2026-02-20", ibOrderID="second", underlyingSymbol="DEMO"),
    ])
    ownership = tmp_path / "user.sqlite"
    before = database.read_bytes()
    history = read_history(database)
    workspace = RiskWorkspace(history=history, ownership_path=ownership)
    day = date(2026, 1, 16)
    boundary = date(2026, 1, 10)
    common = ("Written puts", "credit", boundary)

    assert workspace.research(day, "USD", "tail", *common).net_pnl == 98
    drawdown = workspace.research(day, "USD", "drawdown", *common)
    sizing = workspace.research(day, "USD", "sizing", *common)
    assert drawdown is sizing
    assert not drawdown.episodes and sizing.severity.eligible_count == 1
    assert workspace.research(day, "USD", "assignments", *common).completed == 0
    earlier, later = workspace.research(day, "USD", "behaviour", *common).windows()
    assert sum(len(group.closed) for group in earlier.groups) == 1
    assert later.without_outcome == 1
    assert workspace.expiry(day, "USD").total == 6000

    overview = workspace.overview(day, "USD", boundary)
    assert overview.performance is drawdown
    assert overview.performance.tail == workspace.research(day, "USD", "tail", *common)
    assert overview.assignments == workspace.research(day, "USD", "assignments", *common)
    assert overview.credit == (earlier, later)
    assert overview.overlap == workspace.research(day, "USD", "behaviour", "Written puts", "overlap", boundary).windows()
    assert overview.split == boundary
    assert workspace.overview(day, "EUR", boundary).performance.tail.completed == 0

    review, holdings, identity = workspace.pretrade(
        day, "USD", "DEMO", date(2026, 2, 20), Decimal("35"), 2, Decimal("1.25"),
    )
    assert identity.conid == "100"
    assert (review.portfolio.before, review.portfolio.after, review.expected_gross_premium) == (6000, 13_000, 250)
    assert holdings.long_shares == 0
    assert not ownership.exists()
    assert database.read_bytes() == before

    earlier_day = date(2026, 1, 6)
    assert workspace.expiry(earlier_day, "USD").total == 0
    assert workspace.expiry(day, "USD").total == 6000
    earlier_overview = workspace.overview(earlier_day, "USD", earlier_day)
    assert earlier_overview.performance.tail.as_of == earlier_day
    assert earlier_overview.performance.tail.open_count == 0 < overview.performance.tail.open_count


def test_closed_accounts_leave_current_risk_scope_and_keep_transfer_and_research_history(database, tmp_path):
    outgoing, incoming = _legs(quantity="100")
    statement(database, end=FRIDAY, account="DONOR", closed=FRIDAY, transfers=[outgoing], trades=[
        option("legacy-put", MONDAY, "-1", "2", put_call="P", expiry=FRIDAY, ibOrderID="legacy",
               commission="0", underlyingSymbol="DEMO100"),
        option("assignment", "2026-01-06", "1", "0", put_call="P", expiry=FRIDAY, event="Assignment",
               positionActionID="delivery", commission="0"),
        trade("delivered", "2026-01-06", "100", "10", transactionType="BookTrade", notes="A",
              positionActionID="delivery", commission="0"),
    ])
    statement(database, end=THURSDAY, account="EMPTY-CLOSED", closed=THURSDAY)
    statement(database, account="RECEIVER", transfers=[incoming], trades=[
        trade("sale", NEXT_MONDAY, "-20", "15", commission="0"),
        option("february", NEXT_MONDAY, "-2", "1", conid="501", put_call="P", strike="30",
               expiry="2026-02-20", ibOrderID="february", underlyingSymbol="DEMO100"),
        option("march", NEXT_MONDAY, "-1", "2", conid="502", put_call="P", strike="40",
               expiry="2026-03-20", ibOrderID="march", underlyingSymbol="DEMO100"),
    ])
    ownership = tmp_path / "user.sqlite"
    _confirm(ownership)
    before = database.read_bytes()
    history = read_history(database)
    accounts = {period.broker_account: period.account_id for period in history[1]}
    donor, receiver = accounts["DONOR"], accounts["RECEIVER"]
    assert verified_account_closures(history) == {donor: day(FRIDAY), accounts["EMPTY-CLOSED"]: day(THURSDAY)}
    workspace = RiskWorkspace(history=history, ownership_path=ownership)
    cutoff = day(NEXT_FRIDAY)

    exposure = workspace.expiry(cutoff, "USD")
    assert not exposure.partial and exposure.total == 10_000
    assert {item.account_id: item.status for item in exposure.coverage} == {
        donor: "Closed", accounts["EMPTY-CLOSED"]: "Closed", receiver: "Verified",
    }
    assert [(bucket.total, bucket.share) for bucket in exposure.buckets] == [(6000, Decimal(".6")), (4000, Decimal(".4"))]
    assert not workspace.expiry(cutoff, "GBP").partial and workspace.expiry(cutoff, "GBP").total == 0
    at_closure = {item.account_id: item for item in workspace.expiry(day(FRIDAY), "USD").coverage}
    assert at_closure[donor].status == "Verified" and at_closure[donor].through == day(FRIDAY)

    review, holdings, _ = workspace.pretrade(cutoff, "USD", "DEMO100", date(2026, 2, 27), Decimal("35"), 1, None)
    assert review.portfolio.status == review.expiry.status == "Verified"
    assert (review.portfolio.before, review.portfolio.after, review.expiry.before) == (10_000, 13_500, 0)
    assert holdings.status == "Verified" and (holdings.long_shares, holdings.assigned_shares, holdings.stock_cost) == (80, 80, 800)
    lot, = holdings.current.lots
    assert (lot.acquisition_account_id, lot.acquired, lot.origin) == (donor, day("2026-01-06"), "Put assignment")
    assert all(item.current.long_shares == 0 for item in holdings.accounts if item.status == "Closed")

    split = day("2026-01-11")
    baseline_history = (history[0], tuple(replace(period, closed="") for period in history[1]))
    baseline = RiskWorkspace(history=baseline_history, ownership_path=ownership).overview(cutoff, "USD", split)
    overview = workspace.overview(cutoff, "USD", split)
    assert overview.performance.tail.net_pnl == baseline.performance.tail.net_pnl == 200
    assert overview.performance.tail.completed == baseline.performance.tail.completed == 1
    assert overview.performance.severity == baseline.performance.severity
    assert overview.performance.episodes == baseline.performance.episodes
    assert baseline.performance.tail.partial and not overview.performance.tail.partial
    assert overview.overlap == baseline.overlap and overview.credit == baseline.credit
    assert overview.assignments.assigned_orders == 1
    assert overview.assignments.lineages == baseline.assignments.lineages
    assert database.read_bytes() == before


def test_history_still_requires_statement_coverage_through_verified_closure(database, tmp_path):
    statement(database, end=THURSDAY, account="OLD", closed=FRIDAY,
              trades=[trade("old", MONDAY, "1", "10")])
    statement(database, account="CURRENT")
    workspace = RiskWorkspace(history=read_history(database), ownership_path=tmp_path / "user.sqlite")
    cutoff = day(NEXT_FRIDAY)
    assert not workspace.expiry(cutoff, "USD").partial
    assert workspace.overview(cutoff, "USD", day(NEXT_MONDAY)).performance.tail.partial
    coverage = next(item for item in workspace._insights(as_of=cutoff).coverage.values() if item.closed)
    assert coverage.through == day(THURSDAY)
    assert not coverage.covers_period(DateRange(end=cutoff), cutoff)
    assert coverage.covers_period(DateRange(start=day(NEXT_MONDAY), end=cutoff), cutoff)


@pytest.mark.parametrize("contradiction", ["missing", "conflicting date", "malformed date", "later trade", "later transfer"])
def test_unverified_closure_keeps_original_coverage_requirements(database, tmp_path, contradiction):
    statement(database, end=FRIDAY, closed="" if contradiction == "missing" else FRIDAY,
              trades=[trade("opening", MONDAY, "1", "10")])
    if contradiction in ("conflicting date", "malformed date"):
        statement(database, end=FRIDAY, closed=THURSDAY if contradiction == "conflicting date" else "invalid")
    if contradiction == "later trade":
        statement(database, start=NEXT_FRIDAY, trades=[trade("later", NEXT_FRIDAY, "1", "1")])
    if contradiction == "later transfer":
        outgoing, _ = _legs(when=NEXT_FRIDAY)
        statement(database, start=NEXT_FRIDAY, transfers=[outgoing])
    history = read_history(database)
    assert verified_account_closures(history) == {}
    workspace = RiskWorkspace(history=history, ownership_path=tmp_path / "user.sqlite")
    cutoff = day(NEXT_MONDAY)
    exposure = workspace.expiry(cutoff, "USD")
    assert exposure.partial and exposure.coverage[0].status == "Unavailable"
    assert workspace.overview(cutoff, "USD", day(THURSDAY)).performance.tail.partial


def test_investor_closure_applies_after_date_across_risk_and_preserves_history(database, tmp_path):
    statement(database, end=FRIDAY, account="OLD", trades=[
        trade("legacy", MONDAY, "5", "10", symbol="DEMO100"),
        option("legacy-put", MONDAY, "-1", "1", put_call="P", ibOrderID="legacy", expiry=FRIDAY),
        option("legacy-close", THURSDAY, "1", "0", put_call="P", event="Close", expiry=FRIDAY),
    ])
    statement(database, account="CURRENT", trades=[
        trade("stock", NEXT_MONDAY, "200", "10", symbol="DEMO100"),
        option("open-put", NEXT_MONDAY, "-1", "1", conid="501", put_call="P", expiry="2026-02-20", ibOrderID="current"),
    ])
    sources = BrokerSources(database, tmp_path / "broker.sqlite", tmp_path / "user.sqlite")
    previous_view = sources.view()
    original = database.read_bytes()
    cutoff = day(NEXT_FRIDAY)
    split = day(NEXT_MONDAY)
    baseline = RiskWorkspace(history=previous_view.history, ownership_path=sources.user)
    assert baseline.expiry(cutoff, "USD").partial
    assert baseline.overview(cutoff, "USD", split).performance.tail.partial
    with pytest.raises(SourceError, match="conflicts"):
        sources.confirm_account_closure(previous_view, "OLD", day(MONDAY))
    sources.confirm_account_closure(previous_view, "OLD", day(FRIDAY))
    assert sources.revision != previous_view.revision
    with pytest.raises(SourceError, match="Reload"):
        sources.confirm_account_closure(previous_view, "OLD", None)

    reopened = BrokerSources(database, sources.broker, sources.user)
    view = reopened.view()
    workspace = RiskWorkspace(history=view.history, ownership_path=reopened.user)
    assert not workspace.expiry(cutoff, "USD").partial
    assert workspace.expiry(cutoff, "USD").buckets[0].share == 1
    assert [entry.status for entry in workspace.expiry(day(FRIDAY), "USD").coverage] == ["Verified", "Verified"]
    report, holdings, _ = workspace.pretrade(cutoff, "USD", "DEMO100", day("2026-02-27"), Decimal("10"), 1, None)
    assert report.portfolio.status == report.expiry.status == "Verified"
    assert share_exposure(holdings, report.shares).combined == 300
    tail = workspace.overview(cutoff, "USD", split).performance.tail
    assert tail.net_pnl == baseline.overview(cutoff, "USD", split).performance.tail.net_pnl
    assert not tail.partial

    reopened.confirm_account_closure(view, "OLD", None)
    assert RiskWorkspace(history=reopened.view().history, ownership_path=reopened.user).expiry(cutoff, "USD").partial
    assert database.read_bytes() == original


def test_market_contract_can_identify_new_stock_but_never_supplies_historical_positions(database, tmp_path):
    statement(database, trades=[
        option("open", MONDAY, "-2", "1", underlying="100", strike="30", put_call="P",
               expiry="2026-02-20", ibOrderID="open", underlyingSymbol="OLD"),
    ])
    history = read_history(database)
    workspace = RiskWorkspace(history=history, ownership_path=tmp_path / "user.sqlite")
    cutoff, expiry = day(FRIDAY), date(2026, 2, 20)
    stock = Quote(Instrument(700, "STK", "NEW", "USD", "", "", "", "", "NEW"))
    option_quote = Quote(Instrument(770, "OPT", "NEW PUT", "USD", "20260220", "P", "40", "100", "NEW", 700))
    transfer = MarketSelection(option_quote, stock, 1)
    args = (cutoff, "USD", "700", expiry, Decimal("40"), 1, Decimal("1"))
    manual, _, unknown = workspace.pretrade(*args)
    review, holdings, identity = workspace.pretrade(*args, transfer)
    assert unknown.conid is None and manual.underlying.before is None
    assert identity.conid == "700" and holdings.long_shares == 0
    assert review.as_of == cutoff and review.underlying.before == 0
    assert (review.portfolio.before, review.portfolio.after, review.expected_gross_premium) == (6000, 10000, 100)
    with pytest.raises(ValueError, match="selected standard put"):
        workspace.pretrade(cutoff, "USD", "700", expiry, Decimal("41"), 1, None, transfer)
