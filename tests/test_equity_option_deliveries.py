from datetime import date
from decimal import Decimal

import pytest

from engine.execution import Cash
from engine.options_pnl import load_options_pnl
from engine.realised_pnl import load_realised_pnl
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, statement, trade


AS_OF = date(2026, 2, 1)


def _event(kind, put_call, *, transaction_type="BookTrade"):
    marker = "A" if kind == "Assignment" else "Ex"
    long = kind == "Exercise"
    share_quantity = "100" if long or put_call == "P" else "-100"
    return [
        option("premium", MONDAY, "1" if long else "-1", "2", put_call=put_call),
        option("option-close", FRIDAY, "-1" if long else "1", "0", event=kind,
               put_call=put_call, commission="0", positionActionID="linked"),
        trade("delivery", FRIDAY, share_quantity, "10", commission="-2", taxes="-1",
              transactionType=transaction_type, positionActionID="linked",
              notes=marker if transaction_type == "BookTrade" else ""),
    ]


def _sales(database):
    return {sale.transaction.broker_id: sale for sale in load_realised_pnl(database, as_of=AS_OF).sales}


@pytest.mark.parametrize(("kind", "put_call", "option_net"), [
    ("Assignment", "P", "199"), ("Exercise", "C", "-201"),
])
def test_assigned_or_exercised_buy_allocates_verified_stock_cash_across_sales(database, kind, put_call, option_net):
    statement(database, trades=[
        *_event(kind, put_call),
        trade("partial", NEXT_MONDAY, "-25", "14", commission="-0.25"),
        trade("rest", NEXT_FRIDAY, "-75", "12", commission="-0.75", taxes="-0.50"),
    ])
    sales = _sales(database)
    first, second = sales["partial"].matches[0], sales["rest"].matches[0]
    assert first.quantity == 25 and second.quantity == 75
    assert first.buy_cash + second.buy_cash == Cash(Decimal("-1000"), Decimal("-2"), Decimal("-1"))
    assert (first.buy.transaction.broker_id, first.buy.source.version_id) == (
        second.buy.transaction.broker_id, second.buy.source.version_id,
    )
    assert first.buy.option_event.kind == kind and first.buy.option_event.source.occurrences
    assert sales["partial"].cash.net == Decimal("99")
    assert sales["rest"].cash.net == Decimal("146.50")
    event = next(row for row in load_options_pnl(database, as_of=AS_OF).events if row.kind == kind)
    assert event.cash.net == Decimal(option_net)


def test_written_call_delivery_consumes_existing_long_equity_and_uses_strike_cash(database):
    statement(database, trades=[
        trade("earlier-buy", THURSDAY, "100", "8"), *_event("Assignment", "C"),
    ])
    close = _sales(database)["delivery"]
    assert close.fill.option_event.kind == "Assignment"
    assert close.matches[0].buy.transaction.broker_id == "earlier-buy"
    assert close.cash == Cash(Decimal("200"), Decimal("-3"), Decimal("-1"))
    assert close.cash.net == 196
    event = next(row for row in load_options_pnl(database, as_of=AS_OF).events if row.kind == "Assignment")
    assert event.cash.net == 199


def test_verified_exchange_delivery_posts_only_once_even_in_overlapping_statements(database):
    executions = _event("Assignment", "P", transaction_type="ExchTrade")
    statement(database, trades=[
        *executions, trade("sale", NEXT_MONDAY, "-100", "14"),
        trade("extra-sale", NEXT_FRIDAY, "-100", "14"),
    ])
    statement(database, trades=executions)
    sales = _sales(database)
    match, = sales["sale"].matches
    assert match.quantity == 100 and match.buy.option_event is not None
    assert len(match.buy.source.occurrences) == 2
    assert sales["sale"].cash.net == 396
    assert sales["extra-sale"].issue.status == "Incomplete opening history"


def test_verified_shares_still_post_when_opening_premium_is_unresolved(database):
    opening, close, delivery = _event("Assignment", "P")
    statement(database, trades=[
        opening | {"netCash": "bad"}, close, delivery, trade("sale", NEXT_MONDAY, "-100", "12"),
    ])
    sale = _sales(database)["sale"]
    assert sale.cash.net == 196 and sale.matches[0].buy.option_event is not None
    option_close = next(row for row in load_options_pnl(database, as_of=AS_OF).events if row.kind == "Assignment")
    assert option_close.delivery is not None and option_close.cash is None
    assert option_close.issue.status == "Unverified cash"


@pytest.mark.parametrize(("case", "status"), [
    ("no option link", "Unsupported execution"),
    ("reused link", "Unsupported execution"),
    ("conflicting stock version", "Unresolved source version"),
    ("unreconciled option quantity", "Unsupported execution"),
    ("unreconciled stock cash", "Unsupported execution"),
])
def test_unverified_book_delivery_cannot_release_later_stock_sale(database, case, status):
    opening, event, delivery = _event("Assignment", "P")
    trades = [opening, event, delivery]
    if case == "no option link":
        trades = [delivery]
    elif case == "reused link":
        trades.extend([opening | {"transactionID": "second-open", "conid": "501"},
                       event | {"transactionID": "second-event", "conid": "501"}])
    elif case == "unreconciled option quantity":
        trades = [event, delivery]
    elif case == "unreconciled stock cash":
        trades[-1] = delivery | {"netCash": "999"}
    statement(database, trades=[*trades, trade("sale", NEXT_MONDAY, "-100", "14")])
    if case == "conflicting stock version":
        statement(database, trades=[delivery | {"tradePrice": "11"}])
    sale = _sales(database)["sale"]
    assert sale.cash is None and not sale.matches
    assert sale.issue.status == status
    if case == "unreconciled stock cash":
        assert "net cash" in sale.issue.reason
        assert any(r.delivery for r in load_options_pnl(database, as_of=AS_OF).events)


def test_verified_call_delivery_cannot_sell_more_than_verified_equity_inventory(database):
    statement(database, trades=[trade("earlier-buy", THURSDAY, "60", "8"), *_event("Assignment", "C")])
    close = _sales(database)["delivery"]
    assert close.fill.option_event is not None
    assert close.issue.status == "Incomplete opening history" and close.cash is None and not close.matches
    assert next(r for r in load_options_pnl(database, as_of=AS_OF).events if r.delivery).cash.net == 199
