from decimal import Decimal

import pytest

from engine.broker_sources import SourceMode
from engine.execution import Cash
from engine.insight_metrics import DTE_BANDS, Filters, day_band, statistics
from engine.insights import load_insights
from engine.statement_coverage import DateRange
from engine.strategies import load_performance_replays
from engine.strategy_management import prepare_grouping
from repository.sonictax_snapshot import read_history
from repository.strategy_decisions import save_strategy_decision
from test_broker_sources import AS_OF, backup, flex, sources
from test_equity_movements import _confirm, _legs, _stock_action
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, day, statement, trade
from test_strategy_management import _vertical


def load(database, tmp_path, cutoff=AS_OF):
    return load_insights(history=read_history(database), ownership_path=tmp_path / "user.sqlite", as_of=cutoff)


def put(*args, **kwargs):
    return option(*args, put_call="P", commission="0", **kwargs)


def assert_bridge(report):
    assert report.amount("Booked in period") - report.amount("Uncountable cash") - report.amount(
        "Outside completed cohort") + report.amount("Earlier cash of completed trades") == report.amount("Completed lifetime cash")
    assert sum((p.pnl for p in report.completed), Decimal()) == report.amount("Completed lifetime cash")
    for row in report.observations:
        assert all(e.execution.source.occurrences for e in row.entries)


def test_multifill_overlapping_orders_and_two_date_bases(database, tmp_path):
    last = "2027-01-04"
    first = "2026-12-29"
    statement(database, start=first, end=last, opened=first, trades=[
        put("a", first, "-1", "2", expiry=last, ibOrderID="10"),
        put("b", first, "-2", "2", expiry=last, ibOrderID="10"),
        put("c", "2026-12-30", "-1", "2", expiry=last, ibOrderID="11"),
        put("d", "2026-12-31", "1", "1", expiry=last, event="Close"),
        put("e", last, "2", "0", expiry=last, event="Expiry"),
        put("f", last, "1", "4", expiry=last, event="Close"),
    ])
    model = load(database, tmp_path, day(last))
    report = model.report(Filters("USD", period=DateRange(day(last), day(last))))
    assert_bridge(report)
    assert (report.amount("Booked in period"), report.amount("Earlier cash of completed trades")) == (200, 100)
    assert len(report.completed) == 2
    a, b = sorted(report.completed, key=lambda p:p.key[-1])
    assert (a.pnl, a.contracts, a.dte, a.outcome, a.days, a.capital_days) == (500, 3, 6, "Mixed", 6, 14000)
    assert (b.pnl, b.outcome) == (-200, "Voluntary closure")
    metrics = statistics(report.completed)
    assert (metrics["Expectancy"].value, metrics["Win rate"].value, metrics["Profit factor"].value) == (150, Decimal(".5"), Decimal("2.5"))
    assert metrics["P&L / strike capital"].value == Decimal(".075")
    assert metrics["Expiration frequency"].value == metrics["Expiration contract share"].value == Decimal(".5")
    assert metrics["Opening premium / contract"].value == 200
    assert metrics["Opening premium / contract"].denominator == 4
    assert report.grouped("Calendar year")["2027"]["Completed"].value == 2
    fills = model.entry_fills
    assert len(fills) == 3 and sum(fill.quantity for fill in fills) == 4
    assert [(fill.order, fill.dte) for fill in fills] == [("10", 6), ("10", 6), ("11", 5)]
    assert model.source.project(day(first)).entry_fills == fills[:2]
    earlier = load(database, tmp_path, day("2026-12-31")).report(Filters("USD"))
    assert not earlier.completed and earlier.amount("Outside completed cohort") == 100
    assert all(r.outcome == "Ongoing" for r in earlier.observations)
    assert_bridge(earlier)
    historical = model.report(Filters("USD", period=DateRange(end=day("2026-12-31"))))
    assert not historical.completed and all(r.outcome == "Ongoing" for r in historical.observations)


@pytest.mark.parametrize("days,label", [(0,0),(7,0),(8,1),(14,1),(15,2),(21,2),(22,3),(30,3),(31,4),(45,4),(46,5)])
def test_dte_boundaries(days,label):
    assert day_band(days) == DTE_BANDS[label]


def test_missing_order_zero_day_small_samples_and_equity_short(database, tmp_path):
    statement(database, trades=[
        put("p", MONDAY, "-1", "1", ibOrderID="1", expiry=MONDAY),
        put("x", MONDAY, "1", "1", event="Close", clock="15:00:00", expiry=MONDAY),
        option("missing", MONDAY, "1", "2", conid="501"),
        option("close", THURSDAY, "-1", "3", conid="501", event="Close"),
        trade("short-a", MONDAY, "-1", "10", openCloseIndicator="O", ibOrderID="stock"),
        trade("short-b", MONDAY, "-2", "10", openCloseIndicator="O", ibOrderID="stock"),
        trade("cover", NEXT_MONDAY, "2", "8", openCloseIndicator="C"),
    ])
    # Distinct contracts keep the expiry-day put independent of the long call.
    model = load(database, tmp_path)
    equity = model.report(Filters("USD", "Equities"))
    assert len(equity.observations) == 1 and not equity.completed
    assert equity.amount("Booked in period") != 0
    assert_bridge(equity)
    options = model.report(Filters("USD", "All option orders"))
    assert options.amount("Uncountable cash") == 98
    assert_bridge(options)
    stats = model.report(Filters("USD")).metrics
    assert stats["Breakeven"].value == 1
    assert stats["Win rate"].value == 0 and stats["Profit factor"].value is None
    assert stats["Capital-days"].value == 0 and stats["P&L / capital-day"].value is None


def test_equity_order_partially_sold_after_split_and_transfer(database, tmp_path):
    out, into = _legs("60", when=FRIDAY)
    _confirm(tmp_path / "user.sqlite")
    statement(database, account="DONOR", transfers=[out], trades=[
        trade("stock", MONDAY, "100", "10", ibOrderID="55")])
    statement(database, account="RECEIVER", transfers=[into], actions=[
        _stock_action("split", "FS", "100", "60", day=NEXT_MONDAY, description="SPLIT 2 FOR 1")
    ], trades=[trade("exit", NEXT_FRIDAY, "-30", "12")])
    model = load(database, tmp_path)
    report = model.report(Filters("USD", "Equities"))
    row, = report.observations
    assert row.remaining == 85 and row.status == "Ongoing" and row.references
    receiver = next(a for a, label in model.accounts.items() if label.endswith("RECEIVER"))
    assert model.report(Filters("USD", "Equities", account=receiver)).amount("Booked in period") == row.pnl
    assert_bridge(report)


def test_partial_vertical_removes_only_claimed_contracts(database, tmp_path):
    legs = [dict(x, ibOrderID=x["transactionID"]) for x in _vertical(quantity="2")]
    statement(database, trades=[*legs,
        put("buyback", FRIDAY, "2", "1", conid="502", strike="100", event="Close"),
        put("sell", FRIDAY, "-2", "2", conid="501", strike="95", event="Close")])
    management = load(database, tmp_path).management
    decision = prepare_grouping(management, {key: 1 for key in management.openings})
    save_strategy_decision(tmp_path / "user.sqlite", management.store.revision, decision.id, decision)
    after = load(database, tmp_path)
    raw = after.report(Filters("USD", "All option orders"))
    residual, = after.report(Filters("USD")).completed
    vertical, = after.report(Filters("USD", "Wheels and verticals")).completed
    purchased = after.report(Filters("USD", "Purchased options")).amount("Booked in period")
    assert residual.contracts == 1 and residual.capital == 10000
    assert all(r.capital is None and r.strategy == "Partly attributed to vertical" for r in raw.completed)
    assert vertical.key[-1] == decision.id and vertical.capital is None
    assert raw.amount("Booked in period") == vertical.pnl + residual.pnl + purchased
    assert after.report(Filters("USD", "All strategies")).amount("Booked in period") == raw.amount("Booked in period")


def test_assignment_wheel_and_confirmed_call_bridge(database, tmp_path):
    statement(database, trades=[
        put("put", MONDAY, "-2", "2", ibOrderID="order"),
        put("assign", THURSDAY, "2", "0", event="Assignment", positionActionID="A"),
        trade("shares", THURSDAY, "200", "10", transactionType="BookTrade", notes="A", positionActionID="A"),
        option("call", FRIDAY, "-2", "3", conid="600", ibOrderID="call-order"),
        option("buyback", NEXT_MONDAY, "2", "1", conid="600", event="Close"),
        trade("sale", NEXT_FRIDAY, "-50", "9"),
    ])
    initial = load(database, tmp_path)
    call, = initial.management.covered_calls
    save_strategy_decision(tmp_path / "user.sqlite", initial.management.store.revision,
                           call.decision.id, call.decision, covered_call=True)
    model = load(database, tmp_path)
    puts = model.report(Filters("USD"))
    row, = puts.completed
    wheel, = model.linked_wheels((row,))
    assert row.pnl == 400 and wheel.status == "Ongoing"
    assert puts.metrics["Assignment frequency"].value == 1
    components, lots = model.wheel_details(wheel)
    assert components["Confirmed covered-call P&L"] == call.realised
    assert sum(components.values(), Cash()).net == wheel.pnl
    assert sum(lot.row.shares for lot in lots) == 150 and lots[0].adjusted_cost is not None
    assert wheel.strategies_subtotal == model.management.performance()["Wheel", "USD"].combined.net
    assert wheel.pnl == wheel.strategies_subtotal + call.realised.net
    for cutoff in (day(THURSDAY), day(NEXT_MONDAY), AS_OF):
        report = model.report(Filters("USD", "All strategies", DateRange(end=cutoff)))
        assert_bridge(report)
        assert report.amount("Booked in period") == sum(
            (p.combined for p in model.management.performance(end=cutoff).values()), Cash()).net
    early = load(database, tmp_path, day(THURSDAY))
    assert not early.strategies[0].confirmations
    assert not early.report(Filters("USD", "Wheel")).completed


def test_three_source_modes_and_authoritative_totals(sources):
    xml = flex(("A", {"Trades": [
        put("open", MONDAY, "-1", "4", ibOrderID="1"), put("close", THURSDAY, "1", "2", event="Close"),
        trade("buy", MONDAY, "5", "10", ibOrderID="2"), trade("sell", FRIDAY, "-5", "12"),
    ]}))
    backup(sources.snapshot, ("a.xml", xml))
    modes = [sources.view()]
    sources.select(SourceMode.STANDALONE, modes[0].revision)
    sources.import_file("a.xml", xml, sources.view().revision)
    modes.append(sources.view())
    direct = backup(sources.user.with_name("direct.sqlite"), ("a.xml", xml))
    sources.select(SourceMode.SONICTAX_DIRECT, modes[-1].revision, direct)
    modes.append(sources.view())
    baseline = []
    for view in modes:
        model = load_insights(history=view.history, ownership_path=sources.user, as_of=AS_OF)
        options, equity = load_performance_replays(history=view.history, ownership_path=sources.user, as_of=AS_OF)
        results = []
        for scope, replay, rows in (("All option orders", options, options.events), ("Equities", equity, equity.sales)):
            report = model.report(Filters("USD", scope))
            assert report.amount("Booked in period") == replay.currency_totals(rows)["USD"].net
            assert_bridge(report)
            results.append((len(report.completed), report.metrics["Expectancy"].value))
        baseline.append(results)
    assert baseline[0] == baseline[1] == baseline[2]


@pytest.mark.parametrize("exit_price,expected,factor", [("1", 100, None), ("3", -100, 0)])
def test_one_sided_samples(database, tmp_path, exit_price, expected, factor):
    statement(database, trades=[put("open", MONDAY, "-1", "2", ibOrderID="17"),
                                put("exit", THURSDAY, "1", exit_price, event="Close")])
    result = load(database, tmp_path).report(Filters("USD"))
    assert result.metrics["Profit factor"].value == factor
    assert result.metrics["Expectancy"].value == expected
    assert result.metrics["Largest win" if expected < 0 else "Largest loss"].value is None
    assert result.booked_metric.value == expected


def test_conflicting_order_identity_keeps_booked_cash(database, tmp_path):
    statement(database, trades=[
        put("a", MONDAY, "-1", "2", ibOrderID="1", brokerageOrderID="first"),
        put("b", MONDAY, "-1", "2", ibOrderID="1", brokerageOrderID="second"),
        put("x", THURSDAY, "2", "1", event="Close"),
    ])
    report = load(database, tmp_path).report(Filters("USD"))
    assert not report.completed
    assert report.amount("Booked in period") == report.amount("Uncountable cash") == 200
    assert not report.observations[0].identifiable
    assert_bridge(report)


def test_missing_coverage_is_unavailable_and_a_verified_empty_filter_is_zero(database, tmp_path):
    statement(database, omit_transfers=True, trades=[put("unobserved", MONDAY, "-1", "2", ibOrderID="4")])
    result = load(database, tmp_path).report(Filters("USD"))
    assert result.partial and result.booked_metric.value is None
    assert result.diagnostics and not result.completed
    statement(database, account="OTHER", trades=[put("verified", MONDAY, "-1", "2", ibOrderID="5"),
                                                put("exit", THURSDAY, "1", "1", event="Close")])
    model = load(database, tmp_path)
    other = next(key for key, name in model.accounts.items() if name.endswith("OTHER"))
    empty = model.report(Filters("USD", account=other, dte="46+"))
    assert not empty.partial and empty.booked_metric.value == 0 and empty.metrics["Expectancy"].value is None


def test_two_delivery_fills_one_wheel_and_call_away(database, tmp_path):
    statement(database, trades=[
        put("open", MONDAY, "-2", "2", ibOrderID="10"),
        put("assign-1", THURSDAY, "1", "0", event="Assignment", positionActionID="a"),
        put("assign-2", THURSDAY, "1", "0", event="Assignment", positionActionID="b"),
        trade("stock-1", THURSDAY, "100", "10", transactionType="BookTrade", notes="A",
              ibOrderID="delivery", positionActionID="a"),
        trade("stock-2", THURSDAY, "100", "10", transactionType="BookTrade", notes="A",
              ibOrderID="delivery", positionActionID="b"),
        option("call", FRIDAY, "-2", "1", conid="501", strike="11", ibOrderID="20"),
        option("call-away", NEXT_MONDAY, "2", "0", conid="501", strike="11", event="Assignment",
               commission="0", positionActionID="c"),
        trade("stock-out", NEXT_MONDAY, "-200", "11", transactionType="BookTrade", notes="A", positionActionID="c"),
    ])
    model = load(database, tmp_path)
    wheel, = model.report(Filters("USD", "Wheel")).completed
    components, holdings = model.wheel_details(wheel)
    assert not holdings and set(components) == {"Realised equity P&L", "Realised put premium", "Call-away option P&L"}
    assert model.report(Filters("USD", "Written calls")).wheels == (wheel,)
    assert len(model.report(Filters("USD", "All strategies")).completed) == 1
    assert wheel.pnl == sum((p.combined for p in model.management.performance().values()), Cash()).net


def test_mixed_assignment_order_and_losing_completed_wheel(database, tmp_path):
    statement(database, trades=[
        put("open", MONDAY, "-2", "1", ibOrderID="10"),
        put("close", THURSDAY, "1", "0.5", event="Close"),
        put("assigned", FRIDAY, "1", "0", event="Assignment", positionActionID="shares"),
        trade("stock", FRIDAY, "100", "10", transactionType="BookTrade", notes="A", positionActionID="shares"),
        trade("dispose", NEXT_MONDAY, "-100", "5"),
    ])
    model = load(database, tmp_path)
    options = model.report(Filters("USD"))
    order, = options.completed
    wheel, = options.wheels
    assert order.outcome == "Mixed" and order.pnl == 150
    assert options.metrics["Assignment frequency"].value == 1
    assert options.metrics["Assignment contract share"].value == Decimal("0.5")
    assert wheel.status == "Completed" and wheel.pnl == -402
    assert model.report(Filters("USD", "All strategies")).amount("Booked in period") == -352
    assert not model.report(Filters("USD", "Wheel", DateRange(end=day(FRIDAY)))).completed
