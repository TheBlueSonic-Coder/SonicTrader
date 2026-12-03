from datetime import date
from decimal import Decimal
from fractions import Fraction

import pytest

from engine.execution import Cash
from engine.realised_pnl import AccountPair, Ownership, OwnershipError, load_realised_pnl, revoke_ownership, save_ownership
from repository.transfer_ownership import load_ownership
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, statement, trade


AS_OF = date(2026, 2, 1)
TUESDAY = "2026-01-06"
PAIR = AccountPair.between("IBKR", "DONOR", "RECEIVER")


def _confirm(path, start=MONDAY, end=NEXT_FRIDAY):
    save_ownership(Ownership(PAIR, date.fromisoformat(start), date.fromisoformat(end)), path)


def _run(database, ownership=None):
    return load_realised_pnl(database, as_of=AS_OF, ownership_path=ownership)


def _sales(result):
    return {sale.transaction.broker_id: sale for sale in result.sales}


def _legs(quantity="4", when=THURSDAY, **extras):
    values = {
        "transactionID": "paired-transfer", "assetCategory": "STK", "conid": "100",
        "type": "INTERNAL", "date": when, "currency": "USD", "cashTransfer": "0",
    } | extras
    return (
        values | {"direction": "OUT", "quantity": f"-{quantity}", "account": "RECEIVER"},
        values | {"direction": "IN", "quantity": quantity, "account": "DONOR"},
    )


def _stock_action(identifier, kind, conid, quantity, *, day=FRIDAY, group="action", **attrs):
    return {
        "transactionID": identifier, "actionID": group, "type": kind, "assetCategory": "STK",
        "conid": conid, "dateTime": day, "quantity": quantity, "currency": "USD", "amount": "0",
        "proceeds": "0", "value": "0",
    } | attrs


def _funds(a, **extras):
    return {
        "transactionID": a["transactionID"], "activityCode": "BUY", "buySell": "BUY",
        "date": a["tradeDate"], "conid": a["conid"], "tradeQuantity": a["quantity"],
        "tradePrice": a["tradePrice"], "currency": "GBP", "levelOfDetail": "BaseCurrency",
        "tradeGross": "100", "tradeCommission": "1", "tradeTax": "0", "amount": "-101",
    } | extras


def test_ownership_dates_update_and_revoke_without_touching_source(database, tmp_path):
    path = tmp_path / "sonictrade.sqlite"
    original = database.read_bytes()
    assert load_ownership(path) == {}
    revoke_ownership(PAIR, path)
    assert not path.exists()
    _confirm(path)
    assert load_ownership(path)[PAIR].covers(date.fromisoformat(THURSDAY))
    _confirm(path, start=NEXT_MONDAY)
    assert not load_ownership(path)[PAIR].covers(date.fromisoformat(THURSDAY))
    revoke_ownership(PAIR, path)
    assert load_ownership(path) == {}
    with pytest.raises(OwnershipError):
        _confirm(database)
    with pytest.raises(OwnershipError):
        revoke_ownership(PAIR, database)
    assert database.read_bytes() == original


def test_partial_transfer_preserves_source_cost_and_receiver_acquisition_order(database, tmp_path):
    out, into = _legs()
    statement(database, account="DONOR", transfers=[out], trades=[
        trade("oldest", MONDAY, "3", "10", commission="-0.30", taxes="-0.03"),
        trade("donor-newer", TUESDAY, "3", "12", commission="-0.30", taxes="-0.03"),
        trade("donor-sale", NEXT_MONDAY, "-2", "20"),
    ])
    statement(database, account="RECEIVER", transfers=[into], trades=[
        trade("receiver-old", MONDAY, "1", "8", clock="09:00:00"),
        trade("receiver-sale", NEXT_MONDAY, "-4", "20"), trade("receiver-rest", NEXT_FRIDAY, "-1", "20"),
    ])
    statement(database, account="DONOR", transfers=[out])
    path = tmp_path / "sonictrade.sqlite"
    unconfirmed = _sales(_run(database, path))
    assert all(sale.issue.status == "Transfer" for sale in unconfirmed.values())
    _confirm(path, start=NEXT_MONDAY)
    assert _sales(_run(database, path))["receiver-sale"].issue.status == "Transfer"
    _confirm(path)
    result = _run(database, path)
    sales = _sales(result)
    moved = [match for sale in sales.values() for match in sale.matches if match.movements]
    assert [(m.buy.transaction.broker_id, m.quantity) for m in sales["receiver-sale"].matches] == [
        ("receiver-old", 1), ("oldest", 3),
    ]
    assert sum((m.quantity for m in moved), Decimal(0)) == 4
    costs = [m.buy_cash for s in sales.values() for m in s.matches if m.buy.transaction.broker_id == "donor-newer"]
    assert sum(costs, Cash()) == Cash(Decimal(-36), Decimal("-0.30"), Decimal("-0.03"))
    transfer, = result.movements
    assert transfer.applied and len(transfer.movement.sources) == 3
    assert "economic FIFO" in transfer.reason
    revoke_ownership(PAIR, path)
    assert not _sales(_run(database, path))["receiver-sale"].cash


@pytest.mark.parametrize(("variant", "reason"), [
    ("specific", ""), ("different dates", "contradictory"), ("no lot", "original broker lot"),
    ("insufficient", "insufficient"), ("same day", "same-day"), ("unmatched", "reciprocal"),
    ("version", "Competing"), ("cost conflict", "costs disagree"),
])
def test_transfer_respects_exact_lot_and_rejects_contradictory_evidence(database, tmp_path, variant, reason):
    out, into = _legs("2" if variant != "insufficient" else "6")
    if variant in ("specific", "different dates", "no lot"):
        out["openDateTime"] = FRIDAY if variant == "no lot" else TUESDAY
        into["openDateTime"] = MONDAY if variant == "different dates" else out["openDateTime"]
    if variant == "cost conflict":
        out["cost"], into["cost"] = "100", "101"
    buys = [trade("old", MONDAY, "2", "10"), trade("newer", TUESDAY, "2", "13")]
    if variant == "same day":
        buys.append(trade("same-day", THURSDAY, "1", "12"))
    statement(database, account="DONOR", transfers=[out], trades=buys)
    statement(database, account="RECEIVER", transfers=[] if variant == "unmatched" else [into], trades=[
        trade("sale", NEXT_MONDAY, "-2", "20"),
        trade("independent-open", MONDAY, "1", "8", conid="200"),
        trade("independent-sale", NEXT_MONDAY, "-1", "12", conid="200"),
    ])
    if variant == "version":
        statement(database, account="DONOR", transfers=[out | {"quantity": "-3"}])
    path = tmp_path / "sonictrade.sqlite"
    _confirm(path)
    result = _run(database, path)
    sales = _sales(result)
    assert sales["independent-sale"].cash.net == 2
    if reason:
        assert not sales["sale"].cash and not any(row.applied for row in result.movements)
        assert any(reason in row.reason for row in result.movements)
    else:
        match, = sales["sale"].matches
        assert match.buy.transaction.broker_id == "newer"
        assert "Specific original lot" in match.movements[0].detail


def test_forward_split_after_transfer_preserves_original_cost(database, tmp_path):
    out, into = _legs("2")
    statement(database, account="DONOR", transfers=[out], trades=[trade("original", MONDAY, "2", "10", taxes="-1")])
    statement(database, account="RECEIVER", transfers=[into], actions=[
        _stock_action("forward", "FS", "100", "2", description="SPLIT 2 FOR 1"),
    ], trades=[trade("sale", NEXT_MONDAY, "-4", "12")])
    path = tmp_path / "sonictrade.sqlite"
    _confirm(path)
    match, = _sales(_run(database, path))["sale"].matches
    assert match.quantity == 4 and match.buy.moment.date() == date.fromisoformat(MONDAY)
    assert match.buy_cash == Cash(Decimal(-20), Decimal(-1), Decimal(-1))
    assert [m.kind for m in match.movements] == ["Transfer", "Split"]


@pytest.mark.parametrize(("variant", "message"), [
    ("rounded", ""), ("outside bound", "rounding bound"), ("occupied", "already has"), ("linked cash", "Linked cash"),
])
def test_reverse_split_conserves_exact_quantity_and_cash_across_original_lots(database, variant, message):
    delivered = "0.583334" if variant == "outside bound" else "0.583333"
    buys = [trade("first", MONDAY, "2", "10"), trade("second", TUESDAY, "5", "11", taxes="-0.50")]
    if variant == "occupied":
        buys.append(trade("existing", TUESDAY, "1", "20", conid="101"))
    statement(database, trades=[*buys, trade("sale", NEXT_MONDAY, f"-{delivered}", "200", conid="101")],
              actions=[
        _stock_action("removal", "RS", "100", "-7", description="SPLIT 1 FOR 12"),
        _stock_action("receipt", "RS", "101", delivered, description="SPLIT 1 FOR 12"),
    ], cash=[{"transactionID": "cash-in-lieu", "relatedTransactionID": "receipt",
              "dateTime": FRIDAY, "amount": "1"}] if variant == "linked cash" else [])
    result = _run(database)
    sale = _sales(result)["sale"]
    if message:
        assert message in result.movements[0].reason and not sale.cash
    else:
        assert "broker-rounded" in result.movements[0].reason
        assert [m.buy.transaction.broker_id for m in sale.matches] == ["first", "second"]
        assert sum(Fraction(m.quantity) for m in sale.matches) == Fraction(delivered)
        assert sum((m.buy_cash for m in sale.matches), Cash()) == Cash(Decimal(-75), Decimal(-2), Decimal("-0.50"))
        assert sum((m.sale_cash for m in sale.matches), Cash()) == sale.fill.cash


@pytest.mark.parametrize("flag", ["R", "RP"])
def test_funds_equivalent_overlaps_deduplicate_without_losing_sources(database, flag):
    buy = trade("buy", MONDAY, "2", "8", notes=flag)
    evidence = _funds(buy, balance="200")
    statement(database, trades=[buy, trade("sale", NEXT_MONDAY, "-2", "15", notes="IA;P")], funds=[evidence])
    statement(database, trades=[buy], funds=[evidence | {"balance": "999", "tradePrice": "8.0"}])
    sale = _sales(_run(database))["sale"]
    assert sale.cash.net == 12
    assert len(sale.matches[0].buy.funds) == 2
    assert len({source.file_sha256 for source in sale.matches[0].buy.funds}) == 2


@pytest.mark.parametrize("variant", ["mismatched funds", "competing funds", "bad IA cash", "unknown IA flags"])
def test_execution_flags_require_reconciled_trade_and_matching_funds(database, variant):
    flags = "IA;UNKNOWN" if variant == "unknown IA flags" else "IA" if variant == "bad IA cash" else "R"
    buy = trade("buy", MONDAY, "2", "8", notes=flags)
    if variant == "bad IA cash":
        buy["netCash"] = "1"
    funds = [_funds(buy)]
    if variant == "mismatched funds":
        funds[0]["tradePrice"] = "9"
    statement(database, trades=[buy, trade("sale", NEXT_MONDAY, "-2", "15")], funds=funds)
    if variant == "competing funds":
        statement(database, trades=[buy], funds=[_funds(buy, tradeCommission="2")])
    sale = _sales(_run(database))["sale"]
    assert sale.issue.status == "Unsupported execution" and not sale.matches


def test_merger_and_spin_off_evidence_stays_out_of_fifo(database):
    statement(database, actions=[
        _stock_action("surrender", "TC", "100", "-10", description="1 FOR 2", group="merger"),
        _stock_action("merger-receipt", "TC", "101", "5", description="1 FOR 2", group="merger"),
        _stock_action("spin-receipt", "SO", "201", "2", description="1 FOR 3", group="spin", underlyingConid="200"),
    ], cash=[{"transactionID": "merger-cash", "relatedTransactionID": "merger-receipt", "dateTime": FRIDAY,
              "amount": "2.00", "currency": "USD"}], trades=[
        trade("donor-purchase", MONDAY, "10", "10"),
        trade("merger-sale", NEXT_MONDAY, "-5", "12", conid="101"),
        trade("parent-buy", MONDAY, "6", "10", conid="200"),
        trade("parent-sale", NEXT_MONDAY, "-6", "12", conid="200"),
        trade("spin-sale", NEXT_MONDAY, "-2", "12", conid="201"),
    ])
    result = _run(database)
    sales = _sales(result)
    assert all(sale.issue.status == "Corporate action" and not sale.cash for sale in sales.values())
    merger = next(r for r in result.movements if "Merger" in r.movement.detail)
    assert "2.00 USD" in merger.movement.detail and "1/2" in merger.movement.detail
    assert len(merger.movement.sources) == 3 and "Final settlement" in merger.reason
