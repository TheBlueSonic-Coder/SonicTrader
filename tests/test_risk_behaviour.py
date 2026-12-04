from datetime import date
from decimal import Decimal

from engine.risk_behaviour import behaviour_report
from test_insights import load
from test_options_pnl import option
from test_realised_pnl import database, statement


def test_monitor_bounds_outcomes_and_uses_exact_first_execution_references(database, tmp_path):
    def put(identifier, day, conid, qty, price, *, expiry, **kwargs):
        return option(identifier, day, qty, price, put_call="P", conid=conid, expiry=expiry,
                      strike="100", commission="0", underlyingSymbol="DEMO", **kwargs)

    statement(database, trades=[
        put("first", "2026-01-05", "501", "-1", "3", expiry="2026-01-09", ibOrderID="A", clock="09:30:00"),
        put("later-fill", "2026-01-05", "501", "-1", "1", expiry="2026-01-09", ibOrderID="A", clock="11:00:00"),
        put("exit-a", "2026-01-06", "501", "2", "3", expiry="2026-01-09", event="Close"),
        put("expiring-later", "2026-01-08", "502", "-1", "3", expiry="2026-01-16", ibOrderID="B"),
        put("exit-b", "2026-01-09", "502", "1", "1", expiry="2026-01-16", event="Close"),
        put("later-window", "2026-01-12", "503", "-1", "1", expiry="2026-01-16", ibOrderID="C"),
        put("exit-c", "2026-01-13", "503", "1", "0", expiry="2026-01-16", event="Close"),
    ])
    model = load(database, tmp_path, cutoff=date(2026, 1, 16))
    report = behaviour_report(model, currency="USD", pattern="credit", split=date(2026, 1, 10))
    earlier, later = report.windows()
    upper, lower = earlier.groups
    closed, = upper.closed
    assert (upper.opened, upper.losses, upper.pooled_per_1000, upper.gross_loss_per_1000) == (2, 1, -10, 10)
    assert not lower.closed
    assert (closed.observed, closed.opening_reference, closed.pnl) == (Decimal(".03"), "first", -200)
    withheld, = (row for row in earlier.orders if row.pnl is None)
    assert withheld.opening_reference == "expiring-later"
    assert withheld.outcome_reason == "Contract expiry extends past verified follow-up"
    assert withheld.closed is None
    assert earlier.without_outcome == 1
    lower_later = later.groups[1]
    assert len(lower_later.closed) == 1 and lower_later.net == 100
    assert len(report.shared_underlyings()) == 1
    assert not any(window.orders for window in report.windows(common_groups=True))
