from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction

import pytest

from engine.dashboard import DateRange, load_dashboard
from engine.execution import EXECUTION_CONTEXT, Cash
from engine.realised_pnl import load_realised_pnl
from engine.strategies import project_strategies
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, day, statement, trade
from test_strategies import _put_delivery


AS_OF = date(2026, 2, 1)


def test_calendar_presets_cross_year_and_handle_leap_february():
    today = date(2024, 1, 19)
    assert DateRange.for_preset("month", today) == DateRange(date(2024, 1, 1), today)
    assert DateRange.for_preset("previous-month", today) == DateRange(date(2023, 12, 1), date(2023, 12, 31))
    assert DateRange.for_preset("year", today) == DateRange(date(2024, 1, 1), today)
    assert DateRange.for_preset("previous-year", today) == DateRange(date(2023, 1, 1), date(2023, 12, 31))
    assert DateRange.for_preset("previous-month", date(2024, 3, 7)).end == date(2024, 2, 29)
    assert DateRange.for_preset("all", today) == DateRange()
    with pytest.raises(ValueError, match="From date"):
        DateRange(day(FRIDAY), day(MONDAY))


def test_terminal_fifo_slices_and_opening_day_premium_are_independent(database):
    statement(database, trades=[
        option("written", MONDAY, "-3", "2", commission="0", put_call="P", underlyingSymbol="WRITTEN"),
        option("buyback", THURSDAY, "1", "1", commission="0", put_call="P", event="Close"),
        option("flat", NEXT_MONDAY, "1", "2", commission="0", put_call="P", event="Close"),
        option("expire", NEXT_FRIDAY, "1", "0", commission="0", put_call="P", event="Expiry"),
        option("first-long", MONDAY, "1", "1", conid="600", underlying="200", commission="0", underlyingSymbol="LONG"),
        option("second-long", THURSDAY, "1", "3", conid="600", underlying="200", commission="0"),
        option("one-close-two-lots", FRIDAY, "-2", "2", conid="600", underlying="200", commission="0", event="Close"),
    ])
    data = load_dashboard(database, as_of=AS_OF)
    opening = data.report(None, "USD", DateRange(day(MONDAY), day(MONDAY)))
    assert opening.totals.premium == Cash(Decimal(600))
    assert opening.totals.average_premium == 200
    assert opening.totals.options == Cash()
    assert opening.premium_openings == 1

    selected = DateRange(day(THURSDAY), day(NEXT_FRIDAY))
    result = data.report(None, "USD", selected)
    assert result.totals.premium == Cash()
    assert result.underlyings["200"].totals.premium == Cash()
    assert result.underlyings["200"].outcomes.wins == result.underlyings["200"].outcomes.losses == 1
    assert (result.outcomes.wins, result.outcomes.losses, result.outcomes.breakevens) == (3, 1, 1)
    assert result.option_events == 4 and result.outcomes.count == 5
    assert result.totals.options.net == 300
    assert result.outcomes.win_rate == Fraction(3, 5)
    assert result.outcomes.average_days == Fraction(26, 5)
    assert result.outcomes.expiry_rate == Fraction(1, 5)
    assert result.segments["Short"].count == result.segments["Put"].count == 3
    assert result.segments["Long"].count == result.segments["Call"].count == 2
    assert result.cumulative[0][1].combined == Cash()
    assert result.cumulative[-1][1].combined == result.totals.performance.combined


def test_assignment_equity_exit_and_short_cover_reconcile_across_views(database):
    statement(database, trades=[
        option("put", MONDAY, "-1", "2", put_call="P"),
        *_put_delivery(),
        trade("stock-sale", FRIDAY, "-100", "11"),
        trade("short", MONDAY, "-2", "20", conid="200", openCloseIndicator="O"),
        trade("cover", FRIDAY, "2", "17", conid="200", openCloseIndicator="C"),
    ])
    data = load_dashboard(database, as_of=AS_OF)
    strategies = project_strategies(data.options, data.equity, data.as_of)
    details = load_realised_pnl(database, as_of=AS_OF)
    dates = DateRange(day(THURSDAY), day(FRIDAY))
    result = data.report(None, "USD", dates)
    assert result.totals.premium == Cash()
    assert result.outcomes.assignment_rate == 1
    assert result.totals.options.net == 199
    assert result.totals.equity.net == 102
    assert result.totals.performance.combined.net == 301
    assert result.totals.performance.combined.direct_costs == 5
    assert details.currency_totals(details.filtered_sales(None, dates.start, dates.end))["USD"] == result.totals.equity
    events = data.options.filtered_events(None, dates.start, dates.end)
    assert data.options.currency_totals(events)["USD"] == result.totals.options
    assert data.options.written_premiums(events) == {}
    assert strategies.performance(strategies.rows, currency="USD", start=dates.start, end=dates.end) == {
        (key, "USD"): row.totals.performance for key, row in result.underlyings.items()
    }
    for buckets in (result.weekly, result.monthly):
        assert sum((item.performance.combined for item in buckets.values()), Cash()) == result.totals.performance.combined


def test_no_currency_mixing_and_distinct_account_cutoffs(database):
    statement(database, account="USD ACCOUNT", trades=[
        option("usd", MONDAY, "-1", "2", expiry="2026-02-20", put_call="P"),
    ])
    statement(database, account="GBP ACCOUNT", end=FRIDAY, trades=[
        trade("buy", MONDAY, "1", "10", currency="GBP"),
        trade("sell", THURSDAY, "-1", "15", currency="GBP"),
    ])
    data = load_dashboard(database, as_of=AS_OF)
    usd_account = next(key for key, label in data.accounts.items() if label.endswith("USD ACCOUNT"))
    assert data.currencies(None) == ("GBP", "USD")
    assert data.currencies(usd_account) == ("USD",)
    pound = data.report(None, "GBP", DateRange())
    assert pound.totals.equity.net == 3 and pound.totals.premium.net == 0
    assert not pound.positions
    assert pound.zero_exposure_accounts == data.accounts.keys()
    result = data.report(None, "USD", DateRange(day(NEXT_MONDAY), day(NEXT_FRIDAY)))
    assert result.partial and result.has_observation and result.totals.performance.combined == Cash()
    assert {item.through for item in result.observations} == {day(FRIDAY), day(NEXT_FRIDAY)}
    assert {window.at_cutoff for window in result.capital} == {Decimal(0), Decimal(1000)}
    assert result.zero_exposure_accounts == data.accounts.keys() - {usd_account}
    assert [window.timeline is not None for window in result.capital].count(True) == 1
    assert result.cumulative[-1][0].date() == day(NEXT_FRIDAY)
    assert set(result.monthly) == {date(2026, 1, 1)}
    no_coverage = data.report(None, "USD", DateRange(date(2026, 2, 3), date(2026, 2, 4)))
    assert not no_coverage.has_observation
    assert not no_coverage.weekly and not no_coverage.monthly and not no_coverage.cumulative
    assert no_coverage.partial
    assert any(window.at_cutoff == 1000 for window in no_coverage.capital)


def test_cash_only_problem_preserves_exposure_and_undated_issue_remains_visible(database):
    statement(database, trades=[
        option("valid-open", MONDAY, "-2", "2", put_call="P", expiry="2026-02-20"),
        option("cash-bad", THURSDAY, "1", "3", put_call="P", expiry="2026-02-20", event="Close", netCash="123"),
        option("conflict", MONDAY, "1", conid="601"),
    ])
    statement(database, trades=[option("conflict", FRIDAY, "1", conid="601")])
    data = load_dashboard(database, as_of=AS_OF)
    report = data.report(None, "USD", DateRange(day(THURSDAY), day(THURSDAY)))
    assert report.totals.options == Cash() and report.outcomes.win_rate is None
    assert any(issue.day is None and issue.issue.status == "Unresolved source version" for issue in report.diagnostics)
    assert any(issue.issue.status == "Unverified cash" for issue in report.diagnostics)
    capital, = report.capital
    assert capital.timeline.peak == 2000
    assert capital.timeline.capital_days == 0 and capital.average is None
    assert capital.at_cutoff == 1000


def test_capital_clipping_preserves_split_requirements_and_same_day_peak(database):
    statement(database, trades=[
        option("pre-split", MONDAY, "-2", strike="20", put_call="P", expiry="2026-02-20"),
        option("post-split-close", NEXT_MONDAY, "2", strike="10", put_call="P", expiry="2026-02-20", event="Close"),
        option("same-day-open", FRIDAY, "-1", conid="600", strike="50", put_call="P", clock="09:00:00"),
        option("same-day-close", FRIDAY, "1", conid="600", strike="50", put_call="P", clock="11:00:00", event="Close"),
    ], actions=[{
        "transactionID": "split", "assetCategory": "OPT", "conid": "500", "actionID": "action",
        "dateTime": FRIDAY, "type": "FS", "description": "SPLIT 2 FOR 1", "quantity": "-2",
        "amount": "0", "proceeds": "0", "value": "0",
    }])
    data = load_dashboard(database, as_of=AS_OF)
    report = data.report(None, "USD", DateRange(day(FRIDAY), day(NEXT_FRIDAY)))
    capital, = report.capital
    assert capital.timeline.peak == 9000
    assert capital.timeline.capital_days == 20000
    assert capital.timeline.points[0][1] == 4000
    assert [(moment.hour, value) for moment, value in capital.timeline.points[1:3]] == [(9, 9000), (11, 4000)]
    assert capital.timeline.points[-1][1] == capital.at_cutoff == 2000
    with localcontext(EXECUTION_CONTEXT):
        assert capital.average == Decimal("20000") / 7
    remaining, = report.positions
    assert remaining.row.quantity == 2 and remaining.row.contract.strike == 10
    assert not capital.partial


def test_missing_put_expiry_keeps_only_the_observed_requirement(database):
    statement(database, trades=[option("open", MONDAY, "-1", put_call="P", expiry=FRIDAY)])
    data = load_dashboard(database, as_of=AS_OF)
    past = data.report(None, "USD", DateRange(day(MONDAY), day(THURSDAY)))
    history, = past.capital
    assert history.timeline.peak == 1000 and history.average == 1000
    assert not history.partial
    assert history.at_cutoff == 0 and history.cutoff_partial
    later = data.report(None, "USD", DateRange(day(FRIDAY), day(NEXT_FRIDAY)))
    history, = later.capital
    assert history.partial and history.average is None
    assert history.timeline.peak == 0
    assert later.positions[0].row.issue.status == "Missing expiry evidence"


def test_all_time_reports_the_gap_before_a_later_statement(database):
    statement(database, end=FRIDAY, trades=[option("open", MONDAY, "-1", put_call="P")])
    statement(database, start="2026-01-13", trades=[])
    data = load_dashboard(database, as_of=AS_OF)
    report = data.report(None, "USD", DateRange())
    coverage, = report.observations
    assert coverage.through == day(FRIDAY) and coverage.shortfall
    assert report.partial and report.totals.premium.net == 99
    assert report.cumulative[-1][0].date() == day(FRIDAY)


def test_weekly_buckets_cross_year_keep_empty_weeks_and_use_trade_dates(database):
    opened = "2025-12-26"
    statement(database, start=opened, opened=opened, trades=[
        option("open", opened, "-1", "2", put_call="P"),
        option("buyback", "2025-12-29", "1", "1", put_call="P", event="Close"),
        trade("equity-open", "2025-12-29", "1", "10"),
        trade("equity-close", "2026-01-02", "-1", "15"),
        option("last-opening", NEXT_MONDAY, "-1", conid="600", put_call="P", expiry="2026-02-20"),
    ])
    data = load_dashboard(database, as_of=AS_OF)
    report = data.report(None, "USD", DateRange(day("2025-12-27"), day(NEXT_MONDAY)))
    assert list(report.weekly) == [day(start) for start in ("2025-12-22", "2025-12-29", MONDAY, NEXT_MONDAY)]
    first, crossing, empty, last = report.weekly.values()
    assert first.performance.combined == empty.performance.combined == Cash()
    assert first.premium == crossing.premium == empty.premium == Cash()
    assert crossing.options.net == 98 and crossing.equity.net == 3
    assert last.premium.net == report.totals.premium.net == 99
    assert sum((week.performance.combined for week in report.weekly.values()), Cash()) == report.totals.performance.combined


def test_zero_exposure_classification_leaves_long_and_unresolved_accounts_visible(database):
    statement(database, account="ZERO", trades=[option("closed", MONDAY, "-1"), option("exit", FRIDAY, "1", event="Close")])
    statement(database, account="LONG", trades=[option("long-call", MONDAY, "1", expiry="2026-02-20")])
    statement(database, account="UNRESOLVED", trades=[option("unknown-call", MONDAY, "-1", buySell="UNKNOWN")])
    data = load_dashboard(database, as_of=AS_OF)
    report = data.report(None, "USD", DateRange(day(THURSDAY), day(FRIDAY)))
    assert {data.accounts[account] for account in report.zero_exposure_accounts} == {"IBKR · ZERO"}
