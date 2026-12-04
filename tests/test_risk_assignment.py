from dataclasses import replace
from decimal import Decimal

from engine.income import Category, DateRange, load_income
from engine.insight_metrics import Filters
from engine.risk_assignment import AssignmentCash, assignment_followthrough
from repository.strategy_decisions import save_strategy_decision
from test_equity_movements import _stock_action
from test_income import cash
from test_insights import load, put
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, day, statement, trade


def assigned_stock(identifier, day_text, shares, *, action):
    return trade(identifier, day_text, shares, "10", transactionType="BookTrade", notes="A", positionActionID=action)


def test_mixed_order_uses_only_assigned_put_cash_and_raw_stock_pnl(database, tmp_path):
    # The separate income posting would reverse the combined loss if included.
    dividend = cash("dividend", "Dividends", "450", "2026-01-10", conid="100", symbol="DEMO100")
    statement(database, cash=[dividend], trades=[
        put("open", MONDAY, "-2", "1", ibOrderID="101"),
        put("close", THURSDAY, "1", "0.5", event="Close"),
        put("assigned", FRIDAY, "1", "0", event="Assignment", positionActionID="a"),
        assigned_stock("stock", FRIDAY, "100", action="a"),
        trade("dispose", NEXT_MONDAY, "-100", "5"),
    ])
    model = load(database, tmp_path, day(NEXT_FRIDAY))
    income = load_income(database, as_of=day(NEXT_FRIDAY)).report(None, "USD", DateRange())
    assert income.instruments["100"].totals.get(Category.DIVIDEND) == Decimal(450)
    cohort = assignment_followthrough(model, currency="USD")
    assert cohort.assigned_orders == cohort.completed_orders == cohort.completed == 1
    assert cohort.positive_put_negative_combined == 1 and not cohort.partial
    assert not cohort.ongoing and not cohort.incomplete and not cohort.unlinked_orders
    assert cohort.completed_totals == AssignmentCash(
        Decimal(100), Decimal(-502), Decimal(0), None, Decimal(-402), Decimal(-402),
    )
    assert model.report(Filters("USD")).completed[0].pnl == Decimal(150)
    lineage, = cohort.lineages
    assert lineage.opening_orders == 1 and lineage.original_shares == 100 and lineage.remaining_shares == 0
    assert (lineage.assignment_day, lineage.through, lineage.exit_route) == (
        day(FRIDAY), day(NEXT_MONDAY), "Other stock exit",
    )

    early = assignment_followthrough(load(database, tmp_path, day(FRIDAY)), currency="USD")
    assert early.completed == 0 and early.ongoing == 1 and early.ongoing_booked == Decimal(100)
    assert early.completed_totals == AssignmentCash()
    assert early.lineages[0].cash.combined is None
    assert early.lineages[0].remaining_shares == 100
    assert assignment_followthrough(model, currency="EUR").completed_totals == AssignmentCash()


def test_shared_delivery_counts_two_opening_orders_once_and_conserves_call_away_cash(database, tmp_path):
    statement(database, trades=[
        put("open-1", MONDAY, "-1", "2", ibOrderID="101"),
        put("open-2", THURSDAY, "-1", "2", ibOrderID="102"),
        put("assigned", FRIDAY, "2", "0", event="Assignment", positionActionID="a"),
        assigned_stock("stock", FRIDAY, "200", action="a"),
        option("call", NEXT_MONDAY, "-2", "1", conid="501", strike="11", ibOrderID="201"),
        option("call-away", NEXT_FRIDAY, "2", "0", conid="501", strike="11", event="Assignment",
               commission="0", positionActionID="b"),
        trade("stock-out", NEXT_FRIDAY, "-200", "11", transactionType="BookTrade", notes="A", positionActionID="b"),
    ])
    cohort = assignment_followthrough(load(database, tmp_path, day(NEXT_FRIDAY)), currency="USD")
    assert cohort.assigned_orders == cohort.completed_orders == 2 and cohort.completed == 1
    lineage, = cohort.lineages
    assert lineage.opening_orders == 2 and lineage.exit_route == "Call-away"
    assert lineage.cash == AssignmentCash(Decimal(400), Decimal(198), Decimal(199), None, Decimal(797), Decimal(797))
    assert cohort.completed_totals == lineage.cash


def test_booked_covered_call_cash_is_visible_only_after_confirmed_allocation(database, tmp_path):
    statement(database, trades=[
        put("open", MONDAY, "-2", "2", ibOrderID="101"),
        put("assigned", THURSDAY, "2", "0", event="Assignment", positionActionID="a"),
        assigned_stock("stock", THURSDAY, "200", action="a"),
        option("call", FRIDAY, "-2", "3", conid="501", ibOrderID="201"),
        option("buyback", NEXT_MONDAY, "2", "1", conid="501", event="Close"),
        trade("partial", NEXT_FRIDAY, "-50", "9"),
    ])
    initial = load(database, tmp_path, day(NEXT_FRIDAY))
    report = assignment_followthrough(initial, currency="USD")
    assert report.ongoing_booked == Decimal("348.75")
    assert report.lineages[0].cash.confirmed_calls is None
    call, = initial.management.covered_calls
    save_strategy_decision(tmp_path / "user.sqlite", initial.management.store.revision,
                           call.decision.id, call.decision, covered_call=True)

    confirmed = load(database, tmp_path, day(NEXT_FRIDAY))
    result = assignment_followthrough(confirmed, currency="USD")
    lineage, = result.lineages
    assert lineage.original_shares == 200 and lineage.remaining_shares == 150
    assert lineage.cash == AssignmentCash(
        Decimal(400), Decimal("-51.25"), Decimal(0), Decimal(398), None, Decimal("746.75"),
    )
    assert result.completed_totals == AssignmentCash() and result.ongoing_booked == lineage.cash.booked


def test_unverified_delivery_is_counted_without_a_fabricated_result(database, tmp_path):
    statement(database, trades=[
        put("open", MONDAY, "-1", "2", ibOrderID="101"),
        put("assigned", THURSDAY, "1", "0", event="Assignment", positionActionID="missing"),
    ])
    model = load(database, tmp_path, day(FRIDAY))
    result = assignment_followthrough(model, currency="USD")
    assert result.assigned_orders == result.incomplete_orders == result.unlinked_orders == 1
    assert result.completed == 0 and not result.lineages and result.partial
    assert result.completed_totals == AssignmentCash()


def test_conflicting_stock_delivery_claims_leave_assigned_orders_unlinked(database, tmp_path):
    statement(database, trades=[
        put("open", MONDAY, "-1", "2", ibOrderID="101"),
        put("assigned", THURSDAY, "1", "0", event="Assignment", positionActionID="a"),
        assigned_stock("stock", THURSDAY, "100", action="a"),
        trade("dispose", FRIDAY, "-100", "11"),
    ])
    model = load(database, tmp_path, day(FRIDAY))
    wheel, = model.strategies
    conflicting = replace(wheel, key=("conflict", *wheel.key))
    test_model = replace(model, strategies=(wheel, conflicting))
    result = assignment_followthrough(test_model, currency="USD")
    assert result.ambiguous_deliveries == result.unlinked_orders == 1
    assert not result.lineages and result.completed_totals.combined is None



def test_unseeded_shared_origin_still_blocks_overlapping_lineage_cash(database, tmp_path):
    statement(database, trades=[
        put("open", MONDAY, "-2", "2", ibOrderID="101"),
        put("assignment-1", THURSDAY, "1", "0", event="Assignment", positionActionID="a"),
        put("assignment-2", THURSDAY, "1", "0", event="Assignment", positionActionID="b"),
        trade("stock-1", THURSDAY, "100", "10", transactionType="BookTrade", notes="A",
              positionActionID="a", ibOrderID="301"),
        trade("stock-2", THURSDAY, "100", "10", transactionType="BookTrade", notes="A",
              positionActionID="b", ibOrderID="301"),
        trade("dispose", FRIDAY, "-200", "11"),
    ])
    model = load(database, tmp_path, day(FRIDAY))
    wheel, = model.strategies
    first, second = wheel.stocks
    order, = model.standalone
    seed = first.stock_origin.source.version_id
    selected = replace(order, delivery_ids={seed})
    overlap = replace(wheel, key=("overlap", *wheel.key), stocks=[second])
    conflicting = replace(model, standalone=(selected,), strategies=(wheel, overlap))
    result = assignment_followthrough(conflicting, currency="USD")
    assert result.ambiguous_deliveries == result.unlinked_orders == 1
    assert not result.lineages and result.completed_totals.combined is None



def test_remaining_shares_use_current_split_units_and_original_assignment_quantity_stays_fixed(database, tmp_path):
    split = _stock_action("split", "FS", "100", "100", day=FRIDAY, description="SPLIT 2 FOR 1")
    statement(database, actions=[split], trades=[
        put("open", MONDAY, "-1", "2", ibOrderID="101"),
        put("assigned", THURSDAY, "1", "0", event="Assignment", positionActionID="a"),
        assigned_stock("stock", THURSDAY, "100", action="a"),
        trade("sale", NEXT_MONDAY, "-30", "6"),
    ])
    analysis = load(database, tmp_path, day(NEXT_FRIDAY))
    result = assignment_followthrough(analysis, currency="USD")
    lineage, = result.lineages
    assert result.ongoing == 1 and not result.partial
    assert (lineage.original_shares, lineage.remaining_shares) == (100, 170)



def test_linked_incomplete_lineage_retains_reason_and_withholds_unknown_totals(database, tmp_path):
    split = _stock_action("unmatched-split", "FS", "100", "90", day=FRIDAY, description="SPLIT 2 FOR 1")
    statement(database, actions=[split], trades=[
        put("open", MONDAY, "-1", "2", ibOrderID="101"),
        put("assigned", THURSDAY, "1", "0", event="Assignment", positionActionID="a"),
        assigned_stock("stock", THURSDAY, "100", action="a"),
    ])
    model = load(database, tmp_path, day(NEXT_FRIDAY))
    result = assignment_followthrough(model, currency="USD")
    lineage, = result.lineages
    assert result.incomplete == 1 and result.partial and not result.unlinked_orders
    assert lineage.status == "Incomplete" and lineage.issues
    assert lineage.original_shares is None and lineage.remaining_shares is None
    assert lineage.cash == result.completed_totals == AssignmentCash()
