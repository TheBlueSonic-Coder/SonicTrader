from decimal import Decimal

import pytest

from engine.risk_holdings import load_pretrade_holdings, pretrade_holdings, share_exposure
from engine.risk_pretrade_context import dated_stock_positions, resolve_underlying
from engine.risk_workspace import RiskWorkspace
from repository.sonictax_snapshot import read_history
from test_equity_movements import _confirm, _legs, _stock_action
from test_insights import put
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, day, statement, trade


def source(database, tmp_path, cutoff=FRIDAY):
    return load_pretrade_holdings(history=read_history(database), ownership_path=tmp_path / "user.sqlite",
                                  as_of=day(cutoff))


def test_verified_assignment_subset_uses_only_held_fifo_shares_and_native_cost(database, tmp_path):
    statement(database, trades=[
        put("put", MONDAY, "-1", "2", ibOrderID="open"),
        put("assignment", THURSDAY, "1", "0", event="Assignment", positionActionID="a"),
        trade("assigned", THURSDAY, "100", "10", transactionType="BookTrade", notes="A",
              positionActionID="a", commission="0", symbol="SAME"),
        trade("purchase", FRIDAY, "20", "15", commission="0", clock="11:00:00", symbol="SAME"),
        trade("sale", FRIDAY, "-40", "14", clock="12:00:00", symbol="SAME"),
        trade("unrelated", MONDAY, "250", "8", conid="200", symbol="SAME"),
    ])

    report = pretrade_holdings(source(database, tmp_path), underlying="100", currency="USD")
    assert report.status == "Verified"
    assert (report.long_shares, report.short_shares, report.assigned_shares, report.stock_cost) == (80, 0, 60, 900)
    assert report.current.assigned_stock_cost == Decimal(600)
    assert report.current.average_stock_cost == Decimal("11.25")
    account, = report.accounts
    assert [(lot.origin, lot.shares, lot.opening_amount) for lot in account.lots] == [
        ("Stock purchase", 20, Decimal(300)), ("Put assignment", 60, Decimal(600)),
    ]
    purchase, assigned = account.lots
    assert purchase.option_event_version_id is None
    assert assigned.option_event_version_id and assigned.acquisition_account_id == account.account_id
    assert assigned.shares_at_acquisition == assigned.shares


def test_stale_account_is_kept_separate_from_statement_only_verified_zero(database, tmp_path):
    statement(database, end=THURSDAY, account="OLD", trades=[trade("p", MONDAY, "12", "10", commission="0")])
    statement(database, account="COVERED")
    state = source(database, tmp_path)
    report = pretrade_holdings(state, underlying="100", currency="USD")
    accounts = {item.status: item for item in report.accounts}
    stale, clear = accounts["Stale"], accounts["Verified"]

    assert report.status == "Partial" and report.long_shares is None and report.assigned_shares is None
    assert clear.long_shares == 0 and clear.assigned_shares == 0 and clear.stock_cost == Decimal(0)
    assert stale.long_shares is None and stale.last_observed.long_shares == 12 and stale.through == day(THURSDAY)
    assert pretrade_holdings(state, underlying="100", currency="USD", account=stale.account_id).status == "Stale"
    shares = share_exposure(report, 100)
    assert shares.status == "Verified subtotal" and shares.existing == 0 and shares.combined == 100
    assert shares.increase is None


def test_exact_conid_blocker_hides_unknown_balance_without_contaminating_other_conids(database, tmp_path):
    statement(database, trades=[
        trade("open", MONDAY, "10", "10"),
        trade("bad-sale", THURSDAY, "-2", "10", netCash="0"),
        trade("safe", MONDAY, "9", "10", conid="200"),
    ])
    state = source(database, tmp_path)
    affected = pretrade_holdings(state, underlying="100", currency="USD")
    unaffected = pretrade_holdings(state, underlying="200", currency="USD")
    assert affected.status == "Partial" and affected.long_shares is None
    account, = affected.accounts
    assert account.reason and account.current is None and account.last_observed is None
    assert unaffected.status == "Verified" and unaffected.long_shares == 9


def test_share_counts_cross_native_denominations_without_combining_cash(database, tmp_path):
    statement(database, account="FIRST", trades=[trade("a", MONDAY, "3", "10", commission="0")])
    statement(database, account="SECOND", trades=[trade("b", MONDAY, "5", "8", commission="0", currency="GBP")])
    report = pretrade_holdings(source(database, tmp_path), underlying="100", currency="USD")

    assert report.status == "Verified" and report.long_shares == 8
    assert report.stock_cost is None and report.current.average_stock_cost is None
    assert [(item.currency, item.long_shares, item.stock_cost) for item in report.current.costs_by_currency] == [
        ("GBP", 5, Decimal(40)), ("USD", 3, Decimal(30)),
    ]
    other = next(item for item in report.accounts if item.other_currencies)
    assert other.status == "Verified" and other.long_shares == 5 and other.stock_cost is None
    assert other.lots[0].currency == "GBP"


def test_verified_split_aliases_with_different_surviving_ids_have_no_combined_share_total(database, tmp_path):
    out, into = _legs(when=THURSDAY)
    statement(database, account="DONOR", transfers=[out], trades=[trade("buy", MONDAY, "10", "12", commission="0")])
    statement(database, account="RECEIVER", transfers=[into], actions=[
        _stock_action("split-out", "FS", "100", "-4", description="SPLIT 2 FOR 1"),
        _stock_action("split-in", "FS", "101", "8", description="SPLIT 2 FOR 1"),
    ])
    _confirm(tmp_path / "user.sqlite")
    report = pretrade_holdings(source(database, tmp_path, NEXT_FRIDAY), underlying="100", currency="USD")

    assert report.status == "Partial" and report.long_shares is None
    assert {(item.security_conid, item.status, item.long_shares) for item in report.accounts} == {
        ("100", "Verified", 6), ("101", "Verified", 8),
    }
    receiver = next(item for item in report.accounts if item.security_conid == "101")
    lot, = receiver.lots
    assert lot.shares == 8 and lot.shares_at_acquisition == 4
    assert lot.acquisition_account_id != receiver.account_id
    comparison = share_exposure(report, 100)
    assert comparison.status == "Separate accounts" and comparison.combined is None
    assert {row.quantity for row in comparison.accounts} == {6, 8}


def test_short_inventory_has_separate_share_and_proceeds_columns(database, tmp_path):
    statement(database, trades=[
        trade("short", MONDAY, "-5", "20", openCloseIndicator="O"),
        trade("cover", THURSDAY, "2", "16", openCloseIndicator="C"),
    ])
    report = pretrade_holdings(source(database, tmp_path), underlying="100", currency="USD")
    assert report.status == "Verified"
    assert (report.long_shares, report.short_shares, report.assigned_shares, report.stock_cost) == (0, 3, 0, 0)
    assert report.current.short_proceeds == Decimal("59.4")
    exposure = share_exposure(report, 100)
    assert exposure.existing == -3 and exposure.combined == 97 and exposure.increase is None



def test_before_opening_is_distinct_from_missing_statement_evidence(database, tmp_path):
    statement(database, account="NO-COVERAGE", omit_transfers=True,
              trades=[trade("old", MONDAY, "2", "20")])
    statement(database, account="LATER", start=NEXT_MONDAY, opened=NEXT_MONDAY,
              trades=[trade("future", NEXT_MONDAY, "3", "20")])
    state = source(database, tmp_path)
    result = pretrade_holdings(state, underlying="100", currency="USD")
    assert result.status == "Unavailable"
    accounts = {item.status: item for item in result.accounts}
    assert accounts["Before opening"].long_shares == 0
    assert accounts["Unavailable"].long_shares is None and accounts["Unavailable"].reason



def test_issue_after_verified_cutoff_does_not_overwrite_the_earlier_snapshot(database, tmp_path):
    statement(database, end=THURSDAY, trades=[trade("previous", MONDAY, "12", "10", commission="0")])
    next_tuesday = "2026-01-13"
    statement(database, start=next_tuesday, end=NEXT_FRIDAY, trades=[
        trade("unreconciled", next_tuesday, "-2", "10", netCash="0"),
    ])
    result = pretrade_holdings(source(database, tmp_path, NEXT_FRIDAY), underlying="100", currency="USD")

    assert result.status == "Stale" and result.long_shares is None
    account, = result.accounts
    assert account.last_observed.through == day(THURSDAY)
    assert account.last_observed.long_shares == 12


def _position(conid="101", symbol="NOVA", **fields):
    return dict(conid=conid, symbol=symbol, assetCategory="STK", levelOfDetail="SUMMARY", position="12.5",
                side="Long", reportDate=NEXT_FRIDAY, currency="USD") | fields


def test_blocked_merger_shows_exact_broker_position_separately_from_holdings_replay(database, tmp_path):
    positions = [
        _position(costBasisMoney="600", fifoPnlUnrealized="85"),
        _position("200", "CHECK", position="500"),
        _position(levelOfDetail="LOT", position="5"),
        _position(model="Subset", position="8"),
    ]
    statement(database, trades=[
        trade("predecessor", MONDAY, "20", "10", conid="100", symbol="ORBIT"),
        trade("other", MONDAY, "3", "20", conid="200", symbol="CHECK"),
    ], actions=[
        _stock_action("surrender", "TC", "100", "-20", group="merger", symbol="ORBIT", description="5 FOR 8"),
        _stock_action("delivery", "TC", "101", "12.5", group="merger", symbol="NOVA", description="5 FOR 8"),
    ], open_positions=positions)
    statement(database, start=NEXT_FRIDAY, open_positions=[positions[0]])
    history = read_history(database)
    workspace = RiskWorkspace(history=history, ownership_path=tmp_path / "user.sqlite")
    cutoff = day(NEXT_FRIDAY)
    _, report, identity = workspace.pretrade(cutoff, "USD", "NOVA", day("2026-02-20"), Decimal("20"), 1, None)

    assert identity.conid == "101" and report.status == "Partial"
    assert (report.current, report.long_shares, report.assigned_shares, report.stock_cost) == (None, None, None, None)
    account, = report.accounts
    assert account.lots == () and account.current is None
    assert "Final settlement" in account.reason and account.through == day(FRIDAY)
    observation = account.broker_position
    assert (observation.symbol, observation.conid, observation.as_of, observation.quantity) == (
        "NOVA", "101", cutoff, Decimal("12.5"),
    )
    assert len(observation.sources) == 2
    assert observation.sources[0].locator.endswith("/OpenPositions/OpenPosition[1]")
    assert len(history[0]) == 4  # The summaries never become transactions.

    checked = pretrade_holdings(source(database, tmp_path, NEXT_FRIDAY), underlying="200", currency="USD")
    other, = checked.accounts
    assert other.long_shares == 3 and other.broker_position.quantity == 500
    comparison = share_exposure(checked, 100)
    assert comparison.status == "Verified" and comparison.existing == 500 and comparison.combined == 600
    assert comparison.increase == Decimal(".2") and comparison.accounts[0].replay_disagrees
    predecessor, = pretrade_holdings(source(database, tmp_path, NEXT_FRIDAY), underlying="100", currency="USD").accounts
    assert predecessor.broker_position is None
    assert not dated_stock_positions(history[1], day("2026-01-15"))
    assert not dated_stock_positions(history[1], day("2026-01-17"))
    assert resolve_underlying(history, day("2026-01-15"), "NOVA").conid is None


@pytest.mark.parametrize("change", [{"position": "13"}, {"position": "invalid"}, {"side": "Short"}])
def test_inconsistent_dated_summary_does_not_supply_a_share_position(database, change):
    statement(database, open_positions=[_position()])
    statement(database, start=NEXT_FRIDAY, open_positions=[_position(**change)])
    _, statements = read_history(database)
    assert not dated_stock_positions(statements, day(NEXT_FRIDAY))


def test_dated_stock_summary_keeps_account_and_exact_security_identity(database):
    statement(database, account="FIRST", open_positions=[_position(position="-2.5", side="Short")])
    statement(database, account="SECOND", open_positions=[_position(conid="102"), _position(assetCategory="OPT")])
    history = read_history(database)
    cutoff = day(NEXT_FRIDAY)
    observed = dated_stock_positions(history[1], cutoff)
    assert {(item.conid, item.quantity) for item in observed.values()} == {
        ("101", Decimal("-2.5")), ("102", Decimal("12.5")),
    }
    assert "ambiguous" in resolve_underlying(history, cutoff, "NOVA").reason
    assert resolve_underlying(history, cutoff, "101").conid == "101"


def test_dated_broker_count_survives_incomplete_portfolio_coverage(database, tmp_path):
    statement(database, end=THURSDAY, account="MISSING", trades=[
        trade("older", MONDAY, "5", "10", conid="101", symbol="NOVA"),
    ])
    statement(database, account="CURRENT", trades=[
        trade("recent", MONDAY, "20", "10", conid="101", symbol="NOVA"),
    ], open_positions=[_position(position="20")])
    report = pretrade_holdings(source(database, tmp_path, NEXT_FRIDAY), underlying="101", currency="USD")
    shares = share_exposure(report, 100)
    assert report.status == "Partial" and report.current is None
    assert shares.status == "Verified subtotal"
    assert (shares.existing, shares.added, shares.combined, shares.increase) == (20, 100, 120, 5)
    verified, = shares.accounts
    assert verified.source == "IBKR Open Positions" and not verified.replay_disagrees
