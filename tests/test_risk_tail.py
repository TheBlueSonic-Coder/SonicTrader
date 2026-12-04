from decimal import Decimal

import pytest

from engine.risk_tail import tail_audit
from test_insights import load
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, day, statement


def _order(index, underlying, symbol, close, close_price, *, right="P", currency="USD"):
    contract_terms = {
        "conid": str(1000 + index), "underlying": underlying, "underlyingSymbol": symbol,
        "put_call": right, "currency": currency, "ibCommissionCurrency": currency, "commission": "0",
    }
    return (
        option(f"{index}-open", MONDAY, "-1", "3", ibOrderID=str(index), **contract_terms),
        option(f"{index}-close", close, "1", close_price, event="Close", **contract_terms),
    )


def test_tail_groups_lifetime_net_on_final_completion_and_removes_underlying(database, tmp_path):
    first, close = _order(1, "900", "SAME", FRIDAY, "1")
    first["quantity"] = "-2"
    first["proceeds"] = "600"
    first["netCash"] = "600"
    partial = dict(close, transactionID="1-partial", tradeDate=THURSDAY, dateTime=f"{THURSDAY}T10:00:00",
                   tradePrice="2", proceeds="-200", netCash="-200")
    orders = [
        (first, partial, close),
        _order(2, "901", "SAME", FRIDAY, "8"),
        _order(3, "900", "NEW", NEXT_MONDAY, "2"),
        _order(4, "901", "SAME", NEXT_MONDAY, "6"),
        _order(5, "901", "SAME", NEXT_MONDAY, "5"),
        _order(6, "902", "OTHER", NEXT_MONDAY, "4"),
        _order(7, "902", "OTHER", NEXT_MONDAY, "3.5"),
        _order(8, "902", "OTHER", NEXT_MONDAY, "3"),
        _order(9, "900", "NEW", NEXT_MONDAY, "1", right="C"),
        _order(10, "900", "NEW", NEXT_MONDAY, "1", currency="EUR"),
    ]
    ongoing, _ = _order(11, "903", "ONGOING", NEXT_MONDAY, "1")
    missing_order, missing_close = _order(12, "904", "UNKNOWN", NEXT_MONDAY, "2")
    missing_order.pop("ibOrderID")
    statement(database, trades=[*(trade for order in orders for trade in order), ongoing, missing_order, missing_close])
    source = load(database, tmp_path, cutoff=day(NEXT_FRIDAY)).source
    as_of = day(NEXT_MONDAY)
    result = tail_audit(source, currency="USD", as_of=as_of)

    assert (result.completed, result.wins, result.losses, result.breakeven) == (8, 2, 5, 1)
    assert (result.open_count, result.incomplete_count) == (1, 1)
    assert result.net_pnl == -750
    assert result.median_win == 200
    assert result.gross_loss == 1150
    assert result.worst_loss == -500
    assert result.loss_to_median_win == Decimal("2.5")
    assert result.top_three_loss_share.quantize(Decimal(".000001")) == Decimal(".869565")
    assert [row.pnl for row in result.worst_orders] == [-500, -300, -200]
    assert [(row.day, row.count, row.net_pnl, row.cumulative_pnl) for row in result.daily] == [
        (day(FRIDAY), 2, -200, -200),
        (day(NEXT_MONDAY), 6, -550, -750),
    ]
    assert [(item.symbol, item.count, item.net_pnl, item.remaining_count, item.remaining_pnl)
            for item in result.underlyings] == [
        ("NEW", 2, 400, 6, -1150),
        ("OTHER", 3, -150, 5, -600),
        ("SAME", 3, -1000, 5, 250),
    ]
    assert (result.coverage[0].opened, result.coverage[0].through) == (day(MONDAY), as_of)
    assert result.partial

    later_cohort = tail_audit(source, currency="USD", as_of=as_of, start=as_of)
    assert later_cohort.net_pnl == -550
    assert later_cohort.completed == 6
    earlier_cohort = tail_audit(source, currency="USD", as_of=day(THURSDAY))
    assert earlier_cohort.completed == 0
    assert earlier_cohort.net_pnl is None
    assert not earlier_cohort.daily
    assert tail_audit(source, currency="USD", scope="All option orders", as_of=as_of).completed == 9
    assert tail_audit(source, currency="USD", scope="Written calls", as_of=as_of).net_pnl == 200
    assert tail_audit(source, currency="EUR", as_of=as_of).net_pnl == 200


@pytest.mark.parametrize(("price", "pnl", "median_win", "gross_loss"), [
    ("1", 200, 200, 0),
    ("3", 0, None, 0),
    ("5", -200, None, 200),
])
def test_tail_uses_missing_denominators_and_empty_counterfactual(database, tmp_path, price, pnl, median_win, gross_loss):
    statement(database, trades=_order(1, "900", "SINGLE", FRIDAY, price))
    source = load(database, tmp_path, cutoff=day(NEXT_FRIDAY)).source
    as_of = day(NEXT_FRIDAY)
    row = tail_audit(source, currency="USD", as_of=as_of)

    assert (row.completed, row.net_pnl, row.median_win, row.gross_loss) == (1, pnl, median_win, gross_loss)
    assert row.loss_to_median_win is None
    assert row.top_three_loss_share == (1 if gross_loss else None)
    assert row.underlyings[0].remaining_count == 0
    assert row.underlyings[0].remaining_pnl is None
    empty = tail_audit(source, currency="GBP", as_of=as_of)
    assert empty.net_pnl is None and empty.gross_loss is None
    assert empty.worst_loss is None and empty.top_three_loss_share is None
    assert empty.completed == 0 and not empty.underlyings
    with pytest.raises(ValueError, match="option-order cohort"):
        tail_audit(source, currency="USD", scope="Equities", as_of=as_of)
