from datetime import date
from decimal import Decimal
from fractions import Fraction

import pytest

from engine.execution import Cash
from engine.options_pnl import replay_options_pnl
from engine.realised_pnl import load_realised_pnl, replay_realised_pnl
from engine.strategies import project_strategies
from repository.sonictax_snapshot import read_history
from test_equity_movements import _funds, _stock_action
from test_realised_pnl import (
    FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, statement, trade,
)


AS_OF = date(2026, 2, 1)


def _sales(path, as_of=AS_OF):
    return {s.transaction.broker_id: s for s in load_realised_pnl(path, as_of=as_of).sales}


def _sell_funds(execution, **attrs):
    return _funds(execution, activityCode="SELL", buySell="SELL") | attrs


def test_mixed_execution_reconciles_with_exact_next_closing_quantity(database):
    mixed = trade("mixed", THURSDAY, "-6", "21", openCloseIndicator="C;O", commission="-0.4", taxes="-0.2")
    remainder = trade("residual", FRIDAY, "-0.125", "22", notes="FP")
    corroboration = _sell_funds(mixed, balance="4000")
    statement(database, trades=[
        trade("lot-a", MONDAY, "3", "10"), trade("lot-b", "2026-01-06", "3.125", "12"), mixed, remainder,
    ], funds=[corroboration])
    statement(database, trades=[mixed], funds=[corroboration | {"balance": "5000"}])
    sales = _sales(database)
    sale, last = sales["mixed"], sales["residual"]
    assert sale.fill.source.attributes["openCloseIndicator"] == "C;O"
    assert sale.residual_close.source == last.fill.source
    assert len(sale.fill.funds) == 2
    assert [(m.buy.transaction.broker_id, m.quantity) for m in sale.matches] == [("lot-a", 3), ("lot-b", 3)]
    assert sum((m.sale_cash for m in sale.matches), Cash()) == sale.fill.cash
    assert last.matches[0].quantity == Decimal("0.125")
    assert sale.matches[1].buy_cash + last.matches[0].buy_cash == last.matches[0].buy.cash
    assert all(not s.fill.is_short for s in sales.values())


@pytest.mark.parametrize("problem", [
    "no funds", "contradictory funds", "crossing", "wrong residual", "missing residual", "later than cutoff",
    "intervening buy", "intervening movement", "conflicting execution", "different model", "ambiguous timestamp",
])
def test_mixed_sale_stays_unresolved_without_verified_chronology_and_residual(database, problem):
    opening = trade("open", MONDAY, "6.5", "10")
    mixed = trade("mixed", THURSDAY, "-7" if problem == "crossing" else "-6", "21", openCloseIndicator="C;O")
    remainder = trade("next", NEXT_MONDAY, "-0.75" if problem == "wrong residual" else "-0.5", "22")
    executions = [opening, mixed]
    if problem != "missing residual":
        executions.append(remainder)
    if problem == "different model":
        remainder["model"] = "OTHER"
    if problem == "intervening buy":
        executions.append(trade("later-buy", FRIDAY, "1", "11"))
    if problem == "ambiguous timestamp":
        executions.append(trade("second-next", NEXT_MONDAY, "-0.125", "23"))
    funds = [] if problem == "no funds" else [_sell_funds(mixed)]
    actions = [
        _stock_action("split", "FS", "100", "0.5", day=FRIDAY, description="SPLIT 2 FOR 1"),
    ] if problem == "intervening movement" else []
    statement(database, trades=executions, funds=funds, actions=actions)
    if problem == "contradictory funds":
        statement(database, trades=[mixed], funds=[_sell_funds(mixed, tradePrice="19")])
    if problem == "conflicting execution":
        statement(database, trades=[remainder | {"tradePrice": "19"}])
    sales = _sales(database, date.fromisoformat(FRIDAY) if problem == "later than cutoff" else AS_OF)
    assert sales["mixed"].issue is not None and sales["mixed"].cash is None
    assert sales["mixed"].residual_close is None
    if "next" in sales:
        assert sales["next"].cash is None


@pytest.mark.parametrize("shape", ["ExchTrade", "FracShare"])
def test_lf_reconciles_fractional_inventory_and_li_retains_economic_fifo(database, shape):
    fractional = trade("fractional", THURSDAY, "-0.5", "20", notes="LF", transactionType=shape)
    statement(database, trades=[
        trade("old", MONDAY, "1.5", "10"), trade("recent", "2026-01-06", "1", "15"),
        fractional, trade("tax-lot", FRIDAY, "-1", "22", notes="LI"),
    ], funds=[_sell_funds(fractional)])
    sales = _sales(database)
    assert sales["fractional"].fill.funds
    assert sales["fractional"].cash is not None
    election = sales["tax-lot"]
    assert election.fill.source.attributes["notes"] == "LI"
    assert election.matches[0].buy.transaction.broker_id == "old"


def test_lf_passes_execution_gate_but_opening_cost_and_quantity_are_still_required(database):
    fractional = trade("fractional", THURSDAY, "-0.5", "20", notes="LF", transactionType="FracShare")
    statement(database, trades=[fractional], funds=[_sell_funds(fractional)], actions=[
        _stock_action("spin", "SO", "100", "0.5", day="2026-01-06", description="1 FOR 4"),
    ])
    sale = _sales(database)["fractional"]
    assert sale.fill is not None and sale.fill.funds
    assert sale.issue.status == "Corporate action"
    assert "original cost allocation" in sale.issue.reason
    assert sale.cash is None


def test_short_fifo_partial_covers_preserve_cash_and_leave_no_long_holdings(database):
    statement(database, trades=[
        trade("short-a", MONDAY, "-3", "17", openCloseIndicator="O", commission="-1.25", taxes="-0.1"),
        trade("short-b", "2026-01-06", "-2", "14", openCloseIndicator="O", commission="-0.50"),
        trade("cover-a", THURSDAY, "1", "12", openCloseIndicator="C", commission="-0.3"),
        trade("cover-b", FRIDAY, "4", "10", openCloseIndicator="C", commission="-0.4", taxes="-0.2"),
    ])
    sales = _sales(database)
    assert sales.keys() == {"cover-a", "cover-b"}
    first, last = sales["cover-a"], sales["cover-b"]
    assert first.fill.is_short and last.fill.is_short
    assert [(m.buy.transaction.broker_id, m.quantity) for m in last.matches] == [("short-a", 2), ("short-b", 2)]
    assert first.matches[0].buy_cash + last.matches[0].buy_cash == first.matches[0].buy.cash
    assert sum((m.sale_cash for m in last.matches), Cash()) == last.fill.cash
    assert first.cash + last.cash == Cash(Decimal("27"), Decimal("-2.45"), Decimal("-0.3"))
    tx, statements = read_history(database)
    options = replay_options_pnl(tx, statements, as_of=AS_OF)
    result = replay_realised_pnl(tx, statements, options, {}, as_of=AS_OF, track_holdings=True)
    assert not result.history.checkpoints
    strategies = project_strategies(options, result, AS_OF)
    assert [row.kind for row in strategies.rows] == ["Equity short cover", "Equity short cover"]
    latest = strategies.rows[0]
    assert [entry.transaction.broker_id for entry in latest.executions] == ["short-a", "short-b", "cover-b"]
    assert strategies.performance(strategies.rows)["100", "USD"].equity == first.cash + last.cash


@pytest.mark.parametrize(("problem", "message"), [
    ("crossing", "Crossing"), ("excess cover", "exceeds"), ("mixed ordering", "same broker timestamp"),
    ("unsupported short", "supported stock execution"), ("movement", "short inventory"),
])
def test_short_replay_preserves_long_short_separation_and_isolates_blockers(database, problem, message):
    closing = trade("cover", FRIDAY, "3" if problem == "excess cover" else "2", "10",
                    openCloseIndicator="C", conid="100")
    short = trade("opening", MONDAY, "-2", "15", openCloseIndicator="O",
                  notes="unknown" if problem == "unsupported short" else "")
    trades = [
        short, closing, trade("long-buy", MONDAY, "1", "20", conid="200"),
        trade("independent-long", FRIDAY, "-1", "30", conid="200"),
    ]
    if problem == "crossing":
        trades.append(trade("also-long", THURSDAY, "1", "11"))
    if problem == "mixed ordering":
        closing |= {"tradeDate": MONDAY, "dateTime": short["dateTime"]}
        trades[1] = closing
    actions = [
        _stock_action("split", "FS", "100", "2", day=THURSDAY, description="SPLIT 2 FOR 1"),
    ] if problem == "movement" else []
    statement(database, trades=trades, actions=actions)
    sales = _sales(database)
    assert sales["cover"].issue is not None and message in sales["cover"].issue.reason
    assert sales["cover"].cash is None
    assert "opening" not in sales and sales["independent-long"].cash.net == 8


def test_external_reported_cost_does_not_create_acquisition_inventory(database):
    statement(database, trades=[trade("disposal", FRIDAY, "-2", "10")], transfers=[{
        "transactionID": "receipt", "assetCategory": "STK", "conid": "100", "type": "FOP",
        "direction": "IN", "date": THURSDAY, "quantity": "2", "cost": "5", "currency": "USD",
    }])
    sale = _sales(database)["disposal"]
    assert sale.issue.status == "Transfer"
    assert "lot dates, quantities and signed acquisition cash" in sale.issue.reason
    assert not sale.matches and sale.cash is None
