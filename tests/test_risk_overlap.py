from dataclasses import replace
from decimal import Decimal

from engine.risk_overlap import entry_overlap
from engine.insight_metrics import Filters
from test_insights import load, put
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, day, statement


TUESDAY = "2026-01-06"
WEDNESDAY = "2026-01-07"
NEXT_TUESDAY = "2026-01-13"


def written_orders(model):
    return {order.key[-1]: order for order in model.report(Filters("USD", "Written puts")).observations}


def test_prior_close_uses_remaining_quantity_and_ignores_same_day_entries(database, tmp_path):
    statement(database, trades=[
        put("previous-open", MONDAY, "-2", ibOrderID="101", underlying="100"),
        put("part-close", TUESDAY, "1", event="Close", underlying="100", clock="11:00:00"),
        put("still-open-other", TUESDAY, "-1", ibOrderID="102", strike="20", conid="501", underlying="200",
            underlyingSymbol="REUSED"),
        put("same-day-earlier", WEDNESDAY, "-1", ibOrderID="103", strike="40", conid="502", underlying="100",
            clock="09:00:00"),
        put("target", WEDNESDAY, "-1", ibOrderID="104", conid="503", underlying="100", clock="10:00:00"),
        put("new-underlying", WEDNESDAY, "-1", ibOrderID="105", conid="504", underlying="300",
            underlyingSymbol="REUSED", clock="11:00:00"),
    ])

    model = load(database, tmp_path, day(FRIDAY))
    orders = written_orders(model)
    overlaps = entry_overlap(model, (orders["104"], orders["105"]))
    held = overlaps[orders["104"].key]
    assert (held.band, held.prior_date, held.same_underlying_strike_cash, held.total_strike_cash) == (
        "hit", day(TUESDAY), Decimal(1000), Decimal(3000),
    )
    clear = overlaps[orders["105"].key]
    assert (clear.band, clear.same_underlying_strike_cash, clear.total_strike_cash) == (
        "comparator", Decimal(0), Decimal(3000),
    )


def test_same_day_close_removes_balance_and_keeps_contracts_in_own_account_and_currency(database, tmp_path):
    statement(database, trades=[
        put("previous-open", MONDAY, "-1", ibOrderID="101"),
        put("close", TUESDAY, "1", event="Close"),
        put("eur", MONDAY, "-1", ibOrderID="102", conid="501", underlying="100", strike="30",
            currency="EUR", ibCommissionCurrency="EUR"),
        put("target", WEDNESDAY, "-1", ibOrderID="103", conid="502", underlying="100"),
    ])
    statement(database, account="OTHER", trades=[
        put("other", MONDAY, "-1", ibOrderID="104", conid="503", underlying="100", strike="40"),
    ])

    model = load(database, tmp_path, day(FRIDAY))
    target = written_orders(model)["103"]
    result = entry_overlap(model, (target,))[target.key]
    assert result.band == "comparator" and result.total_strike_cash == Decimal(0)


def test_prior_weekend_cannot_borrow_coverage_from_entry_day_statement(database, tmp_path):
    statement(database, end=FRIDAY, trades=[put("open", MONDAY, "-1", ibOrderID="101")])
    statement(database, start=NEXT_MONDAY, end=NEXT_FRIDAY, trades=[
        put("new-mon", NEXT_MONDAY, "-1", ibOrderID="102", conid="501", underlying="100"),
        put("new-tue", NEXT_TUESDAY, "-1", ibOrderID="103", conid="502", underlying="100"),
    ])

    model = load(database, tmp_path, day(NEXT_TUESDAY))
    orders = written_orders(model)
    contexts = entry_overlap(model, (orders["102"], orders["103"]))
    missed = contexts[orders["102"].key]
    assert missed.band == "unavailable" and missed.same_underlying_strike_cash is None
    assert missed.coverage_through == day(FRIDAY) and missed.reason
    later = contexts[orders["103"].key]
    assert later.band == "hit" and later.same_underlying_strike_cash == Decimal(2000)


def test_unsupported_active_put_does_not_create_a_verified_zero(database, tmp_path):
    statement(database, trades=[
        put("nonstandard", MONDAY, "-1", ibOrderID="101", multiplier="50"),
        put("target", WEDNESDAY, "-1", ibOrderID="102", conid="501", underlying="200"),
    ])
    model = load(database, tmp_path, day(FRIDAY))
    target = written_orders(model)["102"]
    result = entry_overlap(model, (target,))[target.key]
    assert result.band == "unavailable" and result.total_strike_cash is None
    assert "unsupported" in result.reason


def test_opening_requires_supported_terms_and_consistent_timestamps(database, tmp_path):
    statement(database, trades=[put("target", THURSDAY, "-1", ibOrderID="101")])
    model = load(database, tmp_path, day(FRIDAY))
    target = written_orders(model)["101"]
    entry, = target.entries
    source = replace(entry.execution.source, attributes=entry.execution.source.attributes | {"dateTime": ""})
    invalid_timestamp = replace(target, entries=[replace(entry, execution=replace(entry.execution, source=source))])
    result = entry_overlap(model, (invalid_timestamp,))[target.key]
    assert result.band == "unavailable" and "timestamps" in result.reason
    invalid_terms = replace(target, entries=[replace(entry, capital=None)])
    result = entry_overlap(model, (invalid_terms,))[target.key]
    assert result.band == "unavailable" and "terms" in result.reason


    unidentifiable = replace(target, identifiable=False)
    result = entry_overlap(model, (unidentifiable,))[target.key]
    assert result.band == "unavailable" and "order identity" in result.reason


def test_split_waits_for_bounded_evidence_and_reuses_one_exact_replay_per_day(database, tmp_path, monkeypatch):
    import engine.risk_overlap as overlap

    statement(database, trades=[
        put("opening-before-split", MONDAY, "-2", strike="20", expiry="2026-02-20", ibOrderID="101"),
        put("pre-split-context", FRIDAY, "-1", conid="501", underlying="200", ibOrderID="102"),
        put("post-split-unproved-a", NEXT_MONDAY, "-1", conid="502", underlying="300", ibOrderID="103"),
        put("post-split-unproved-b", NEXT_MONDAY, "-1", conid="503", underlying="400", ibOrderID="104"),
        put("first-new-terms", NEXT_MONDAY, "2", strike="10", expiry="2026-02-20", event="Close"),
        put("proved-context", NEXT_TUESDAY, "-1", conid="504", underlying="100", ibOrderID="105"),
    ], actions=[{
        "transactionID": "split", "assetCategory": "OPT", "conid": "500", "actionID": "action",
        "dateTime": FRIDAY, "type": "FS", "description": "SPLIT 2 FOR 1", "quantity": "-2",
        "amount": "0", "proceeds": "0", "value": "0",
    }])
    model = load(database, tmp_path, day(NEXT_TUESDAY))
    orders = written_orders(model)
    calls = []
    real_replay = overlap.replay_options_pnl

    def track_replay(*args, as_of):
        calls.append(as_of)
        return real_replay(*args, as_of=as_of)

    monkeypatch.setattr(overlap, "replay_options_pnl", track_replay)
    result = entry_overlap(model, (order for key, order in orders.items() if key != "101"))
    assert result[orders["102"].key].total_strike_cash == Decimal(4000)
    for key in ("103", "104"):
        assert result[orders[key].key].band == "unavailable"
    assert result[orders["105"].key].same_underlying_strike_cash == Decimal(2000)
    assert calls.count(day("2026-01-11")) == 1 and day(THURSDAY) not in calls
