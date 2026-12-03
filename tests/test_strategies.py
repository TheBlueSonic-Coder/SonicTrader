from datetime import date
from decimal import Decimal

import pytest

from engine.strategies import load_strategies
from test_equity_movements import _confirm, _legs, _stock_action
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, statement, trade


AS_OF = date.fromisoformat(NEXT_FRIDAY)


def _put_delivery(size="1", shares="100", day=THURSDAY):
    return [
        option("put-assignment", day, size, "0", put_call="P", event="Assignment", commission="0",
               positionActionID="put-action"),
        trade("put-shares", day, shares, "10", transactionType="BookTrade", positionActionID="put-action", notes="A"),
    ]


def _wheel(result):
    return next(row for row in result.rows if row.kind == "Wheel call-away")


def test_partial_wheel_prorates_each_opening_and_keeps_original_option_and_stock_cash(database):
    statement(database, trades=[
        option("first-put", MONDAY, "-1", "2", put_call="P"),
        option("second-put", MONDAY, "-1", "4", put_call="P", clock="11:00:00"),
        *_put_delivery(size="2", shares="200"),
        option("write-call", FRIDAY, "-1", strike="13", conid="501"),
        option("call-assignment", NEXT_MONDAY, "1", "0", strike="13", conid="501", event="Assignment",
               commission="0", positionActionID="call-action"),
        trade("call-sale", NEXT_MONDAY, "-100", "13", transactionType="BookTrade", positionActionID="call-action", notes="A"),
    ])
    result = load_strategies(database, as_of=AS_OF)
    wheel = _wheel(result)
    holding = next(row for row in result.rows if row.kind == "Assignment-linked holding")
    assert (wheel.status, wheel.shares, holding.status, holding.shares) == ("Completed", 100, "Ongoing", 100)
    assert wheel.effective_entry == holding.effective_entry == Decimal("7.015")
    assert holding.stock_cost == Decimal("1000.5")
    assert wheel.holding_days == 4 and holding.holding_days == 8
    assert {item.execution.transaction.broker_id: item.cash.net for item in wheel.contributions
            if item.measure == "premium"} == {"first-put": Decimal("99.5"), "second-put": Decimal("199.5"),
                                              "write-call": Decimal("99")}
    assert [item.quantity for item in wheel.contributions if item.measure == "premium"] == [
        Decimal("0.5"), Decimal("0.5"), 1,
    ]
    totals = result.performance(result.rows)["100", "USD"]
    assert (totals.premium.gross, totals.premium.net, totals.options.net, totals.equity.net, totals.combined.net) == (
        700, 697, 697, Decimal("298.5"), Decimal("995.5"),
    )
    assert result.performance((wheel,))["100", "USD"].combined.net == Decimal("696.5")
    assert wheel.through < holding.through


def test_partial_buyback_expiry_and_capital_overlap_have_separate_cash_measures(database):
    statement(database, trades=[
        option("write", MONDAY, "-2", "4", put_call="P"),
        option("buyback", THURSDAY, "1", "1", put_call="P", event="Close"),
        option("expiry", NEXT_FRIDAY, "1", "0", put_call="P", event="Expiry", commission="0"),
        option("overlap", THURSDAY, "-1", "2", put_call="P", conid="999", clock="09:00:00"),
        option("overlap-close", THURSDAY, "1", "1", put_call="P", conid="999", event="Close", clock="11:00:00"),
    ])
    result = load_strategies(database, as_of=AS_OF)
    capital, = result.secured_capital().values()
    assert (capital.peak, capital.capital_days, capital.at_verified_cutoff, capital.uncertain) == (3000, 14000, 0, False)
    performance = result.performance(result.rows)["100", "USD"]
    assert performance.premium.gross == 1000
    assert performance.premium.net == 998
    assert performance.options.net == 796


@pytest.mark.parametrize("missing_expiry", [False, True])
def test_open_put_duration_stops_at_coverage_or_missing_expiry(database, missing_expiry):
    cutoff = NEXT_FRIDAY if missing_expiry else FRIDAY
    statement(database, end=cutoff, trades=[
        option("write", MONDAY, "-1", "2", put_call="P", strike="42"),
    ])
    result = load_strategies(database, as_of=date(2026, 2, 1))
    row, = result.rows
    capital, = result.secured_capital().values()
    assert row.through == date.fromisoformat(cutoff)
    assert capital.peak == 4200
    assert (row.status, capital.at_verified_cutoff, capital.uncertain) == (
        ("Incomplete", 0, True) if missing_expiry else ("Ongoing", 4200, False)
    )
    assert row.contributions[0].measure == "premium"


@pytest.mark.parametrize("extra, expected", [
    ("unrelated", True), ("competing", False), ("ambiguous lots", False), ("coverage break", False),
])
def test_inferred_coverage_requires_one_continuing_lot_set_without_competition(database, extra, expected):
    entries = [
        trade("own", MONDAY, "100", "8"),
        option("call", THURSDAY, "-1", "2"),
        option("buyback", NEXT_MONDAY, "1", "1", event="Close"),
    ]
    if extra in ("unrelated", "competing"):
        entries.append(option("other", FRIDAY, "-1", "2", conid="501",
                              underlying="200" if extra == "unrelated" else "100"))
    if extra == "ambiguous lots":
        entries.append(trade("second-lot", MONDAY, "100", "8", clock="11:00:00"))
    if extra == "coverage break":
        entries.extend([trade("sell-out", FRIDAY, "-100", "8"), trade("buy-later", NEXT_MONDAY, "100", "8")])
    statement(database, trades=entries)
    result = load_strategies(database, as_of=date(2026, 1, 13))
    target = next(row for row in result.rows if any(i.transaction.broker_id == "call" for i in row.executions))
    assert ("Inferred coverage" in target.evidence) == expected
    assert not any(row.kind == "Wheel call-away" for row in result.rows)
    assert result.performance((target,))["100", "USD"].options.net == 98


@pytest.mark.parametrize("matched", [True, False])
def test_roll_candidate_has_no_cash_and_requires_exact_reference(database, matched):
    statement(database, trades=[
        option("old", MONDAY, "-1", "2", put_call="P", expiry=FRIDAY),
        option("buyback", FRIDAY, "1", "1", put_call="P", event="Close", expiry=FRIDAY, orderReference="roll"),
        option("new", FRIDAY, "-1", "3", put_call="P", conid="501", orderReference="roll" if matched else "other"),
    ])
    result = load_strategies(database, as_of=date.fromisoformat(FRIDAY))
    candidates = [row for row in result.rows if row.kind == "Roll candidate"]
    assert len(candidates) == int(matched)
    assert not any(row.contributions for row in candidates)
    assert result.performance(result.rows)["100", "USD"].options.net == 98


def test_transferred_and_split_assignment_conserves_original_share_units_and_put_cash(database, tmp_path):
    out, into = _legs("60", when=FRIDAY)
    statement(database, account="DONOR", transfers=[out], trades=[
        option("write", MONDAY, "-1", "2", put_call="P"), *_put_delivery(),
    ])
    statement(database, account="RECEIVER", transfers=[into], actions=[
        _stock_action("forward", "FS", "100", "60", day=NEXT_MONDAY, description="SPLIT 2 FOR 1"),
    ], trades=[trade("sale", NEXT_FRIDAY, "-30", "12")])
    user = tmp_path / "sonictrade.sqlite"
    _confirm(user)
    result = load_strategies(database, as_of=AS_OF, ownership_path=user)
    exit_row = next(row for row in result.rows if row.kind == "Assignment-linked exit")
    holdings = [row for row in result.rows if row.kind == "Assignment-linked holding"]
    assert (exit_row.shares, exit_row.original_shares) == (30, 15)
    assert sorted((row.shares, row.original_shares) for row in holdings) == [(40, 40), (90, 45)]
    assert exit_row.effective_entry == Decimal("8.02")
    assert len(exit_row.references) == 3
    assert result.performance(result.rows)["100", "USD"].options.net == 199
    assert result.performance(result.rows, exit_row.account)["100", "USD"].options.net == 0


def test_missing_stock_delivery_does_not_hide_unrelated_equity_or_option_profit(database):
    statement(database, trades=[
        option("write", MONDAY, "-1", "2", put_call="P"),
        _put_delivery()[0],
        option("independent", MONDAY, "-1", "2", conid="501", underlying="200"),
        option("independent-exit", NEXT_FRIDAY, "1", "0", conid="501", underlying="200", event="Expiry", commission="0"),
        trade("buy", MONDAY, "10", "8", conid="200"),
        trade("sell", FRIDAY, "-10", "9", conid="200"),
    ])
    result = load_strategies(database, as_of=AS_OF)
    put = next(row for row in result.rows if row.kind == "Written put")
    assert put.status == "Incomplete" and not any(item.measure == "options" for item in put.contributions)
    assert result.performance(result.rows)["200", "USD"].combined.net == 207


def test_transferred_assignment_holding_can_land_in_an_account_without_trades(database, tmp_path):
    out, into = _legs("100", when=FRIDAY)
    statement(database, account="DONOR", transfers=[out], trades=[
        option("write", MONDAY, "-1", "2", put_call="P"), *_put_delivery(),
    ])
    statement(database, account="RECEIVER", transfers=[into])
    user = tmp_path / "sonictrade.sqlite"
    _confirm(user)
    result = load_strategies(database, as_of=AS_OF, ownership_path=user)
    holding, = result.rows
    assert holding.status == "Ongoing" and holding.shares == 100
    assert result.accounts[holding.account] == "IBKR · RECEIVER"
    assert holding.through == AS_OF
    assert result.performance(result.rows)["100", "USD"].options.net == 199


def test_verified_option_split_changes_share_exposure_and_preserves_put_requirement(database):
    statement(database, trades=[
        option("open", MONDAY, "-2", strike="20", expiry="2026-02-20", put_call="P"),
        option("close", NEXT_MONDAY, "2", "1", strike="10", expiry="2026-02-20", event="Close", put_call="P"),
    ], actions=[{
        "transactionID": "split", "assetCategory": "OPT", "conid": "500", "actionID": "action",
        "dateTime": FRIDAY, "type": "FS", "description": "SPLIT 2 FOR 1", "quantity": "-2",
        "amount": "0", "proceeds": "0", "value": "0",
    }])
    result = load_strategies(database, as_of=AS_OF)
    open_position = next(part for part in result.options if part.terminal is None)
    assert [(period.shares, period.secured_capital, period.days) for period in open_position.exposure] == [
        (100, 2000, 4), (200, 2000, 7),
    ]
    capital, = result.secured_capital().values()
    assert (capital.peak, capital.capital_days, capital.at_verified_cutoff) == (4000, 36000, 2000)


def test_weekday_statement_gap_limits_capital_and_keeps_later_close_visible(database):
    statement(database, end=THURSDAY, trades=[option("write", MONDAY, "-1", "2", put_call="P")])
    statement(database, start=NEXT_MONDAY, trades=[
        option("close", NEXT_MONDAY, "1", "1", put_call="P", event="Close"),
        option("purchase", NEXT_MONDAY, "1", "2", conid="501", underlying="200"),
    ])
    result = load_strategies(database, as_of=AS_OF)
    capital, = result.secured_capital().values()
    assert (capital.peak, capital.capital_days, capital.at_verified_cutoff, capital.uncertain) == (1000, 3000, 1000, True)
    assert any(row.issues and "history" in row.issues[0].status.lower() for row in result.rows)
    assert result.performance(result.rows)["100", "USD"].premium.net == 199


def test_buying_an_option_affects_realised_profit_but_not_premium_collected(database):
    statement(database, trades=[
        option("purchase", MONDAY, "1", "1"),
        option("sell", FRIDAY, "-1", "2", event="Close"),
    ])
    result = load_strategies(database, as_of=AS_OF)
    totals = result.performance(result.rows)["100", "USD"]
    assert totals.premium.net == 0 and totals.options.net == 98
