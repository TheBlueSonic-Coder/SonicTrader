from datetime import date
from decimal import Decimal

from engine.risk_workspace import RiskWorkspace
from repository.sonictax_snapshot import read_history
from test_options_pnl import option
from test_realised_pnl import database, statement


def test_all_risk_views_share_dated_inputs_without_changing_existing_evidence(database, tmp_path):
    statement(database, trades=[
        option("a", "2026-01-05", "-1", "2", conid="501", underlying="100", put_call="P",
               strike="50", expiry="2026-01-09", ibOrderID="first", underlyingSymbol="DEMO"),
        option("a-close", "2026-01-06", "1", "1", conid="501", underlying="100", put_call="P",
               strike="50", expiry="2026-01-09", event="Close"),
        option("b", "2026-01-12", "-2", "2", conid="502", underlying="100", put_call="P",
               strike="30", expiry="2026-02-20", ibOrderID="second", underlyingSymbol="DEMO"),
    ])
    ownership = tmp_path / "user.sqlite"
    before = database.read_bytes()
    history = read_history(database)
    workspace = RiskWorkspace(history=history, ownership_path=ownership)
    day = date(2026, 1, 16)
    boundary = date(2026, 1, 10)
    common = ("Written puts", "credit", boundary)

    assert workspace.research(day, "USD", "tail", *common).net_pnl == 98
    drawdown = workspace.research(day, "USD", "drawdown", *common)
    sizing = workspace.research(day, "USD", "sizing", *common)
    assert drawdown is sizing
    assert not drawdown.episodes and sizing.severity.eligible_count == 1
    assert workspace.research(day, "USD", "assignments", *common).completed == 0
    earlier, later = workspace.research(day, "USD", "behaviour", *common).windows()
    assert sum(len(group.closed) for group in earlier.groups) == 1
    assert later.without_outcome == 1
    assert workspace.expiry(day, "USD").total == 6000

    overview = workspace.overview(day, "USD", boundary)
    assert overview.performance is drawdown
    assert overview.performance.tail == workspace.research(day, "USD", "tail", *common)
    assert overview.assignments == workspace.research(day, "USD", "assignments", *common)
    assert overview.credit == (earlier, later)
    assert overview.overlap == workspace.research(day, "USD", "behaviour", "Written puts", "overlap", boundary).windows()
    assert overview.split == boundary
    assert workspace.overview(day, "EUR", boundary).performance.tail.completed == 0

    review, holdings, identity = workspace.pretrade(
        day, "USD", "DEMO", date(2026, 2, 20), Decimal("35"), 2, Decimal("1.25"),
    )
    assert identity.conid == "100"
    assert (review.portfolio.before, review.portfolio.after, review.expected_gross_premium) == (6000, 13_000, 250)
    assert holdings.long_shares == 0
    assert not ownership.exists()
    assert database.read_bytes() == before

    earlier_day = date(2026, 1, 6)
    assert workspace.expiry(earlier_day, "USD").total == 0
    assert workspace.expiry(day, "USD").total == 6000
    earlier_overview = workspace.overview(earlier_day, "USD", earlier_day)
    assert earlier_overview.performance.tail.as_of == earlier_day
    assert earlier_overview.performance.tail.open_count == 0 < overview.performance.tail.open_count
