from decimal import Decimal

from engine.risk_performance import risk_intelligence
from test_insights import load
from test_options_pnl import option
from test_realised_pnl import MONDAY, NEXT_FRIDAY, database, day, statement


def _written(
    order, closed, close_price, *, strike="50", underlying="100", multiplier="100", currency="USD",
):
    terms = {
        "conid": str(800 + order), "underlying": underlying, "underlyingSymbol": "RISK" + underlying,
        "commission": "0", "ibCommissionCurrency": currency, "currency": currency, "put_call": "P",
        "strike": strike, "multiplier": multiplier,
    }
    return (
        option(f"{order}-open", MONDAY, "-1", "5", ibOrderID=str(order), **terms),
        option(f"{order}-close", closed, "1", close_price, event="Close", **terms),
    )


def _model(database, tmp_path, orders):
    statement(database, trades=[fill for order in orders for fill in order])
    return load(database, tmp_path, cutoff=day(NEXT_FRIDAY))


def test_end_of_day_drawdowns_batch_orders_and_break_ties_by_date(database, tmp_path):
    model = _model(database, tmp_path, [
        _written(1, "2026-01-06", "4"),
        _written(2, "2026-01-07", "3.5"),
        _written(3, "2026-01-07", "6.5"),
        _written(4, "2026-01-08", "5.8"),
        _written(5, "2026-01-08", "4.9", underlying="200"),
        _written(6, "2026-01-09", "5"),
        _written(7, "2026-01-12", "4.3"),
        _written(8, "2026-01-13", "5.9"),
        _written(9, "2026-01-14", "4.8"),
    ])
    result = risk_intelligence(model, currency="USD")
    assert [(point.cumulative_pnl, point.drawdown) for point in result.drawdown] == [
        (100, 0), (100, 0), (30, 70), (30, 70), (100, 0), (10, 90), (30, 70),
    ]
    open_episode, recovered = result.episodes
    assert (open_episode.peak_day, open_episode.depth, open_episode.recovery_day) == (day("2026-01-12"), 90, None)
    assert (recovered.peak_day, recovered.trough_day, recovered.recovery_day) == (
        day("2026-01-07"), day("2026-01-08"), day("2026-01-12"),
    )
    assert (recovered.peak_pnl, recovered.trough_pnl, recovered.depth) == (100, 30, 70)
    assert (recovered.count, recovered.wins, recovered.losses, recovered.breakeven) == (2, 1, 1, 0)
    assert [(item.symbol, item.count, item.net_pnl) for item in recovered.contributors] == [
        ("RISK100", 1, -80), ("RISK200", 1, 10),
    ]
    assert sum(row.net_pnl for row in recovered.contributors) == -recovered.depth


def test_zero_baseline_in_selected_window_and_recovery_to_equal_peak(database, tmp_path):
    model = _model(database, tmp_path, [
        _written(1, "2026-01-06", "4"),
        _written(2, "2026-01-07", "5.5"),
        _written(3, "2026-01-08", "4.5"),
    ])
    result = risk_intelligence(model, currency="USD", start=day("2026-01-07"))
    episode, = result.episodes
    assert (episode.peak_day, episode.peak_pnl) == (None, 0)
    assert (episode.trough_day, episode.depth, episode.recovery_day) == (
        day("2026-01-07"), 50, day("2026-01-08"),
    )
    assert result.tail.completed == 2
    early = risk_intelligence(model, currency="USD", end=day("2026-01-06"))
    assert early.tail.completed == 1
    assert not early.episodes
    assert early.drawdown[0].drawdown == 0
    assert early.severity.median_loss_per_1k is None


def test_size_comparison_uses_one_verified_population_and_exact_tied_ranks(database, tmp_path):
    model = _model(database, tmp_path, [
        _written(1, "2026-01-06", "7", strike="100"),
        _written(2, "2026-01-07", "6.5", strike="50"),
        _written(3, "2026-01-08", "8", strike="100"),
        _written(4, "2026-01-09", "6", multiplier="50"),
        _written(5, "2026-01-12", "4", strike="250", currency="EUR"),
    ])
    result = risk_intelligence(model, currency="USD")
    severity = result.severity
    assert result.tail.completed == 4
    assert (severity.eligible_count, severity.excluded_count, severity.excluded_loss_count) == (3, 1, 1)
    assert (severity.median_initial_strike, severity.median_loss_per_1k) == (10_000, -30)
    assert [(row.pnl, row.pnl_per_1k, row.cash_loss_rank, row.normalized_loss_rank) for row in severity.cash_worst] == [
        (-300, -30, 1, 1), (-200, -20, 2, 3), (-150, -30, 3, 1),
    ]
    assert [row.pnl for row in severity.normalized_worst] == [-150, -300, -200]
    assert len({row.order_key for row in severity.orders}) == 3
    assert [(cohort.count, cohort.losses, cohort.weighted_pnl_per_1k) for cohort in severity.cohorts] == [
        (0, 0, None), (1, 1, Decimal(-30)), (2, 2, Decimal(-25)), (0, 0, None),
    ]
    assert risk_intelligence(model, currency="EUR").severity.cohorts[-1].count == 1
    assert risk_intelligence(model, currency="USD", scope="All option orders").severity is None


def test_no_eligible_denominator_and_empty_episode_path(database, tmp_path):
    model = _model(database, tmp_path, [_written(1, "2026-01-06", "6", multiplier="50")])
    nonstandard = risk_intelligence(model, currency="USD")
    assert nonstandard.tail.net_pnl == -50
    assert (nonstandard.severity.eligible_count, nonstandard.severity.excluded_count) == (0, 1)
    assert nonstandard.severity.median_initial_strike is None
    assert not nonstandard.severity.cash_worst and not nonstandard.severity.normalized_worst
    absent = risk_intelligence(model, currency="GBP")
    assert absent.tail.net_pnl is None
    assert not absent.drawdown and not absent.episodes and not absent.severity.orders
