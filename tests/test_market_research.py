"""Generated market sessions; all broker statements and investor stores are disposable."""

from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
import sqlite3

import pytest

from engine.insight_metrics import Filters, statistics
from engine.insights import load_insights
from engine.market_research import (BANDS, COMPONENTS, DIMENSION, MIXED, UNKNOWN, classify, connect_archive,
                                    disconnect_archive, inspect_archive, load_research, research_revision)
from engine.broker_sources import SourceMode
from engine.statement_coverage import DateRange
from test_broker_sources import AS_OF, backup, flex, sources
from test_insights import load, put
from test_realised_pnl import MONDAY, THURSDAY, FRIDAY, NEXT_MONDAY, NEXT_FRIDAY, database, day, statement, trade


def archive(path, rows):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE source_assets (table_name,source_path,sha256,row_count)")
        db.execute("INSERT INTO source_assets VALUES ('market_history','calibration/market_history.csv',?,?)",
                   ("a" * 64, len(rows)))
        db.execute("CREATE TABLE market_history (date,market_safety_band,market_safety_score," +
                   ",".join(COMPONENTS) + ")")
        db.executemany("INSERT INTO market_history VALUES (?,?,?,?,?,?,?,?,?)",
                       [(d, b, 71, *([0.7] * 5), last) for d, b, last in rows])
    return path


def connect(store, path):
    return connect_archive(store, path, inspect_archive(path).fingerprint)


def test_readonly_pin_lifecycle_and_manifest(tmp_path):
    path = archive(tmp_path / "reference.sqlite", [(MONDAY, "GREEN", .5)])
    store = tmp_path / "user.sqlite"
    assert not load_research(store).archive and not store.exists()
    original = sha256(path.read_bytes()).hexdigest()
    result = connect(store, path)
    assert result.fingerprint == original == sha256(path.read_bytes()).hexdigest()
    token = research_revision(store)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE market_history SET market_safety_band='RED'")
    assert "replaced" in load_research(store).status and research_revision(store) != token
    with pytest.raises(ValueError, match="replaced"):
        connect_archive(store, path, original)
    connect(store, path)
    path.unlink()
    assert load_research(store).archive is None and load_research(store).path == path
    archive(path, [(MONDAY, "RED", 1), (MONDAY, "GREEN", 1)])
    with pytest.raises(ValueError, match="unique"):
        inspect_archive(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM market_history WHERE rowid=1")
    with pytest.raises(ValueError, match="row count"):
        inspect_archive(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE source_assets SET source_path='historical_trades.csv'")
    with pytest.raises(ValueError, match="identity"):
        inspect_archive(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE market_history")
    assert "Missing historical market reference tables" in load_research(store).status
    disconnect_archive(store)
    assert load_research(store).path is None and research_revision(store) is None


def test_first_fill_prior_session_and_boundaries(database, tmp_path):
    path = archive(tmp_path / "market.db", [
        ("2025-12-31","RED",1), ("2026-01-02","YELLOW",1), (MONDAY,"GREEN",1),
        ("2026-01-06","RED",None), ("2026-01-07","ORANGE",1), (THURSDAY,"GREEN",1)])
    research = connect(tmp_path / "user.sqlite", path)
    statement(database, trades=[
        put("early", MONDAY, "-1", "1", ibOrderID="m", clock="16:15:00"),
        put("later", "2026-01-06", "-2", "1", ibOrderID="m"),
        put("buyback", FRIDAY, "3", "1", event="Close"),
    ])
    model = load(database, tmp_path)
    row, = model.report(Filters("USD")).completed
    context = model.market_contexts[row.key]
    assert (context.band, context.reference_session, context.timestamp) == ("YELLOW", day("2026-01-02"), MONDAY + "T16:15:00")
    assert len(context.components) == 6 and context.opening.transaction.broker_id == "early"
    earlier = model.report(Filters("USD", period=DateRange(end=day(MONDAY)), market_band="YELLOW"))
    assert len(earlier.observations) == 1 and not earlier.completed and earlier.observations[0].contracts == 1
    for when, band, reason in [
        ("2026-01-02","RED",""), ("2025-12-31","Unavailable","No preceding"),
        ("2025-12-29","Unavailable","outside"), (FRIDAY,"Unavailable","outside"),
        ("2026-01-01","Unavailable","absent"), ("2026-01-07","Unavailable","components"),
        (THURSDAY,"ORANGE",""),
    ]:
        entry = row.entries[0]
        source = entry.execution.source
        attrs = source.attributes | {"tradeDate": when, "dateTime": when + "T20:00:00"}
        fill = replace(entry.execution, source=replace(source, attributes=attrs))
        observed = classify(replace(row, entries=[replace(entry, execution=fill, day=day(when))]), research)
        assert observed.band == band and reason in observed.reason
        if "components" in reason:
            assert observed.reference_session == day("2026-01-06") and observed.components[-1] is None
    disconnect_archive(tmp_path / "user.sqlite")
    fresh = load(database, tmp_path)
    blocked = fresh.report(Filters("USD", market_band="YELLOW"))
    assert blocked.filter_unavailable and blocked.booked_metric.value is None and not blocked.completed
    assert len(fresh.report(Filters("USD")).completed) == 1


def test_connected_research_in_each_broker_mode(sources):
    archive_path = archive(sources.user.with_name("market.db"), [("2026-01-02","RED",1), (MONDAY,"GREEN",1),
                                                               (THURSDAY,"RED",1), (FRIDAY,"YELLOW",1)])
    xml = flex(("A", {"Trades": [
        put("a", MONDAY, "-1", "1", ibOrderID="1"), put("b", THURSDAY, "-3", "2", ibOrderID="2"),
        put("partial", THURSDAY, "1", "1", clock="12:00:00", event="Close"),
        put("exit", FRIDAY, "3", "1", event="Close"),
    ]}))
    backup(sources.snapshot, ("data.xml", xml))
    connect(sources.user, archive_path)
    views = [sources.view()]
    sources.select(SourceMode.STANDALONE, views[0].revision)
    sources.import_file("data.xml", xml, sources.view().revision)
    views.append(sources.view())
    direct = backup(sources.user.with_name("direct.sqlite"), ("data.xml", xml))
    sources.select(SourceMode.SONICTAX_DIRECT, views[-1].revision, direct)
    views.append(sources.view())
    for view in views:
        data = load_insights(history=view.history, ownership_path=sources.user, as_of=AS_OF)
        report = data.report(Filters("USD"))
        assert list(report.grouped(DIMENSION)) == list(BANDS)
        assert (report.matched_orders, report.eligible_orders) == (2, 2)
        assert report.metrics["Mean opening yield per order"].value == Decimal(".15")
        assert report.metrics["Premium / strike capital"].value == Decimal(".175")
        red = data.report(Filters("USD", market_band="RED"))
        green = data.report(Filters("USD", market_band="GREEN"))
        for measure in report.ledger:
            assert red.amount(measure) + green.amount(measure) == report.amount(measure)
        assert red.metrics["Breakeven"].value == 1 and green.metrics["Expectancy"].value == 300
        assert red.metrics["P&L / capital-day"].value == 0
        missing = replace(red.completed[0], entries=[replace(e, capital=None) for e in red.completed[0].entries])
        assert statistics([missing])["Mean opening yield per order"].excluded_count == 1


def test_shared_wheel_attribution_is_independent_of_filters(database, tmp_path):
    path = archive(tmp_path / "market.db", [("2026-01-02","GREEN",1), (MONDAY,"YELLOW",1),
                                           ("2026-01-06","ORANGE",1)])
    connect(tmp_path / "user.sqlite", path)
    statement(database, trades=[
        put("one", MONDAY, "-1", "2", ibOrderID="1"), put("two", "2026-01-06", "-1", "2", ibOrderID="2"),
        put("assign", THURSDAY, "2", "0", event="Assignment", positionActionID="A"),
        trade("shares", THURSDAY, "200", "10", transactionType="BookTrade", notes="A", positionActionID="A"),
        trade("sale", NEXT_FRIDAY, "-50", "9"),
    ])
    model = load(database, tmp_path)
    for band in (None, "GREEN", "YELLOW"):
        report = model.report(Filters("USD", market_band=band))
        ctx, = report.wheel_contexts
        assert ctx.band == MIXED and len(ctx.origins) == 2
        states, cash, days, stocks = report.market_wheels[MIXED]
        assert states["Ongoing"] == (ctx.wheel,) and cash.value is None and days.denominator == 1
        shares, cost = next(iter(stocks.values()))
        assert shares.value == 150 and cost.value == shares.rows[0].stock_cost
        assert not report.market_wheels["GREEN"][0]["Ongoing"]
    before_sale = model.report(Filters("USD", period=DateRange(end=day(NEXT_MONDAY))))
    holding = before_sale.wheel_contexts[0].lots[0].row
    assert holding.shares == 200 and holding.through <= day(NEXT_MONDAY)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE market_history SET oil_safety_01=NULL WHERE date=?", (MONDAY,))
    connect(tmp_path / "user.sqlite", path)
    fresh = load(database, tmp_path)
    ctx, = fresh.report(Filters("USD", market_band="GREEN")).wheel_contexts
    assert ctx.band == UNKNOWN and {fresh.market_contexts[r.key].band for r in ctx.origins} == {"GREEN","Unavailable"}

    # Exercise the attribution layer with a delivery whose second stock slice lost its opening evidence.
    # Its verified first origin remains inspectable, but cannot establish the classification of the whole wheel.
    # Use the complete archive so only missing origin evidence can move this wheel out of Mixed.
    wheel = model.report(Filters("USD")).wheel_contexts[0].wheel
    unresolved = replace(wheel.stocks[0], contributions=())
    damaged = replace(wheel, stocks=[*wheel.stocks, unresolved], issues={"Delivery evidence incomplete"})
    broken = replace(model, strategies=(damaged,))
    result = broken.report(Filters("USD", market_band="GREEN"))
    states, closed_cash, _, _ = result.market_wheels[UNKNOWN]
    assert states["Incomplete"] == (damaged,) and closed_cash.value is None

    # The mean uses each remaining lot's verified date, including dates before the report cutoff.
    lot, = ctx.lots
    short = replace(lot, row=replace(lot.row, start=day(THURSDAY), through=day(FRIDAY)))
    long = replace(lot, row=replace(lot.row, start=day(THURSDAY), through=day(NEXT_FRIDAY)))
    no_date = replace(lot, row=replace(lot.row, through=None, stock_cost=None))
    summary = replace(result, wheel_contexts=(replace(ctx, lots=(short, long, no_date)),))
    _, _, mean_days, stocks = summary.market_wheels[UNKNOWN]
    assert (mean_days.value, mean_days.denominator, mean_days.excluded_count) == (Decimal("4.5"), 2, 1)
    assert mean_days.rows == (short, long)
    assert next(iter(stocks.values()))[1].excluded_count == 1


def test_band_selects_booked_allocations_before_final_completion(database, tmp_path):
    path = archive(tmp_path / "market.db", [("2026-01-02", "GREEN", 1), (MONDAY, "RED", 1)])
    connect(tmp_path / "user.sqlite", path)
    statement(database, trades=[put("open", MONDAY, "-2", "3", ibOrderID="A"),
                                put("partial", THURSDAY, "1", "1", event="Close"),
                                put("last", NEXT_MONDAY, "1", "2", event="Close")])
    model = load(database, tmp_path)
    interim = model.report(Filters("USD", period=DateRange(end=day(FRIDAY)), market_band="GREEN"))
    assert not interim.completed and interim.amount("Booked in period") == interim.amount("Outside completed cohort") == 200
    final = model.report(Filters("USD", period=DateRange(start=day(NEXT_MONDAY)), market_band="GREEN"))
    assert len(final.completed) == 1 and final.amount("Booked in period") == 100
    assert final.amount("Earlier cash of completed trades") == 200 and final.amount("Completed lifetime cash") == 300
    other = model.report(Filters("USD", period=DateRange(start=day(NEXT_MONDAY)), market_band="RED"))
    assert all(not pairs for pairs in other.ledger.values())
