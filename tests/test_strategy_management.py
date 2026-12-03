from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal

import pytest

from engine.broker_sources import BrokerSources, SourceError, SourceMode
from engine.execution import Cash
from engine.strategy_management import available_quantity, load_management, prepare_grouping
from repository.sonictax_snapshot import read_history
from repository.strategy_decisions import StrategyDecisionError, save_strategy_decision
from test_broker_sources import AS_OF, backup, flex, sources
from test_equity_movements import _confirm, _legs, _stock_action
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, day, statement, trade


def _vertical(right="P", bought="95", sold="100", long_price="1", short_price="3", quantity="1"):
    return [
        option("long", MONDAY, quantity, long_price, strike=bought, put_call=right, conid="501"),
        option("short", MONDAY, f"-{quantity}", short_price, strike=sold, put_call=right, conid="502"),
    ]


def _load(database, user, as_of=AS_OF):
    return load_management(history=read_history(database), as_of=as_of, ownership_path=user)


def _confirmed(model):
    return next(row for row in model.positions if row.evidence == "Investor-confirmed")


def _save(model, user, decision):
    save_strategy_decision(user, model.store.revision, decision.id, decision)


def _assert_conservation(model):
    expected = defaultdict(Cash)
    actual = defaultdict(Cash)
    for row in model.analysis.rows:
        for item in row.contributions:
            expected[item.measure, row.currency, item.day, item.execution.source.version_id] += item.cash
    for row in (*model.positions, *model.wheel, *model.equity):
        for item in row.contributions:
            actual[item.measure, row.currency, item.day, item.execution.source.version_id] += item.cash
    assert dict(actual) == dict(expected)


@pytest.mark.parametrize("right,bought,sold,prices,kind,entry,profit,loss,zero", [
    ("P", "95", "100", ("1", "3"), "Bull put credit", 198, 198, 302, "98.02"),
    ("C", "100", "95", ("1", "3"), "Bear call credit", 198, 198, 302, "96.98"),
    ("C", "95", "100", ("3", "1"), "Bull call debit", -202, 298, 202, "97.02"),
    ("P", "100", "95", ("3", "1"), "Bear put debit", -202, 298, 202, "97.98"),
])
def test_vertical_classification_payoff_and_verified_accounting(
    database, tmp_path, right, bought, sold, prices, kind, entry, profit, loss, zero,
):
    user = tmp_path / "user.sqlite"
    statement(database, trades=_vertical(right, bought, sold, *prices))
    model = _load(database, user, day(FRIDAY))
    candidate, = model.candidates
    assert candidate.kind == kind and not user.exists()
    assert all(row.evidence == "Verified lifecycle" for row in model.positions)
    _save(model, user, candidate.decision)
    updated = _load(database, user, day(FRIDAY))
    position = _confirmed(updated)
    assert (position.kind, position.status, position.entry.net) == (kind, "Open", entry)
    assert (position.payoff.maximum_profit, position.payoff.maximum_loss,
            position.payoff.breakeven) == (profit, loss, Decimal(zero))
    assert (Decimal(zero), Decimal(0)) in position.payoff.points
    assert len(position.open_legs) == 2 and not updated.candidates
    assert updated.analysis == model.analysis
    _assert_conservation(updated)


def test_quantity_claims_keep_fifo_close_and_residual_available_for_edit_and_revoke(database, tmp_path):
    user = tmp_path / "user.sqlite"
    statement(database, trades=[
        *_vertical(quantity="2"),
        option("stockless-long-fill", THURSDAY, "1", "2", strike="95", put_call="P", conid="501"),
        option("stockless-short-fill", THURSDAY, "-1", "4", strike="100", put_call="P", conid="502"),
        option("close-long", FRIDAY, "-1", "2", strike="95", put_call="P", conid="501", event="Close"),
        option("close-short-later", NEXT_MONDAY, "2", "1", strike="100", put_call="P", conid="502", event="Close"),
    ])
    cutoff = day(NEXT_MONDAY)
    model = _load(database, user, cutoff)
    keys = {key[4]: key for key in model.openings}
    selection = {key: 1 for key in keys.values()}
    first = prepare_grouping(model, selection)
    _save(model, user, first)
    model = _load(database, user, cutoff)
    old = _confirmed(model)
    assert {leg.terminal.transaction.broker_id for leg in old.legs if leg.terminal} == {"close-long", "close-short-later"}
    assert sorted((leg.side, leg.quantity) for leg in old.open_legs) == [("Long", 1), ("Short", 1)]
    standalone = {row.legs[0].opening.transaction.broker_id: row for row in model.positions if row.payoff is None}
    assert {key: row.entry.net for key, row in standalone.items()} == {
        "long": Decimal("-100.50"), "short": Decimal("299.50"),
    }
    assert available_quantity(model, keys["long"]) == 1
    second = prepare_grouping(model, {keys["long"]: 1, keys["short"]: 1})
    assert {claim.start for claim in second.claims} == {1}
    _save(model, user, second)
    model = _load(database, user, cutoff)
    historical = _load(database, user, day(MONDAY))
    assert _confirmed(historical).id == second.id
    assert any(item.decision.id == first.id for item in historical.review)
    assert available_quantity(model, keys["long"]) == 0
    edited = prepare_grouping(model, {keys["long"]: 1, keys["short"]: 1}, first.id)
    assert {claim.start for claim in edited.claims} == {0}
    _save(model, user, edited)
    with pytest.raises(StrategyDecisionError, match="changed"):
        save_strategy_decision(user, model.store.revision, second.id, None)
    model = _load(database, user, cutoff)
    _assert_conservation(model)
    save_strategy_decision(user, model.store.revision, first.id, None)
    remaining = _load(database, user, cutoff)
    assert _confirmed(remaining).id == second.id
    assert available_quantity(remaining, keys["long"]) == 1
    _assert_conservation(remaining)


def test_assignment_stock_pnl_follows_fifo_through_split_and_transfer(database, tmp_path):
    user = tmp_path / "user.sqlite"
    out, into = _legs("60", when=FRIDAY)
    _confirm(user)
    statement(database, account="DONOR", transfers=[out], trades=[
        *_vertical(bought="5", sold="10"),
        option("assignment", THURSDAY, "1", "0", strike="10", put_call="P", conid="502",
               event="Assignment", commission="0", positionActionID="deliver-put"),
        trade("shares", THURSDAY, "100", "10", transactionType="BookTrade", notes="A", positionActionID="deliver-put"),
        option("expiry", NEXT_FRIDAY, "-1", "0", strike="5", put_call="P", conid="501", event="Expiry", commission="0"),
    ])
    statement(database, account="RECEIVER", transfers=[into],
              actions=[_stock_action("split", "FS", "100", "60", day=NEXT_MONDAY, description="SPLIT 2 FOR 1")],
              trades=[trade("exit", NEXT_FRIDAY, "-30", "12")])
    before = _load(database, user)
    holding, = before.holdings()
    assert (holding.shares, holding.stock_cost, holding.net_put_premium, holding.adjusted_entry) == (
        130, Decimal("850.85"), Decimal("254.15"), Decimal("4.59"),
    )
    receiver_id = next(key for key, name in before.analysis.accounts.items() if name.endswith("RECEIVER"))
    receiver, = before.holdings(account=receiver_id)
    assert (receiver.shares, receiver.stock_entry, receiver.adjusted_entry) == (90, Decimal("5.005"), Decimal("3.51"))
    assert {lot.row.account for lot in receiver.lots} == {receiver_id}
    candidate, = before.candidates
    _save(before, user, candidate.decision)
    after = _load(database, user)
    position = _confirmed(after)
    assert position.status == "Open" and not position.open_legs
    assert position.held_shares == 130
    assert sorted((row.shares, row.original_shares) for row in position.stock) == [(30, 15), (40, 40), (90, 45)]
    assert sum(item.cash.net for item in position.contributions if item.measure == "equity") == Decimal("208.85")
    assert not after.wheel and before.wheel
    assert not after.holdings()
    assert after.analysis == before.analysis
    _assert_conservation(after)


def test_partly_grouped_assignment_shares_its_delivery_between_the_spread_and_wheel(database, tmp_path):
    user = tmp_path / "user.sqlite"
    opening = _vertical(bought="5", sold="10")
    opening[1] = option("short", MONDAY, "-2", "3", strike="10", put_call="P", conid="502")
    statement(database, trades=[
        *opening,
        option("assignment", THURSDAY, "2", "0", strike="10", put_call="P", conid="502",
               event="Assignment", commission="0", positionActionID="put"),
        trade("shares", THURSDAY, "200", "10", transactionType="BookTrade", notes="A", positionActionID="put"),
        trade("exit", FRIDAY, "-80", "13"),
        option("expiry", NEXT_FRIDAY, "-1", "0", strike="5", put_call="P", conid="501", event="Expiry", commission="0"),
    ])
    model = _load(database, user)
    assert not model.candidates
    keys = {key: 1 for key in model.openings}
    _save(model, user, prepare_grouping(model, keys))
    confirmed = _load(database, user)
    position = _confirmed(confirmed)
    wheel, = confirmed.wheel
    assert position.held_shares == wheel.held_shares == 60
    assert {row.shares for row in position.stock} == {40, 60}
    assert {row.shares for row in wheel.stock} == {40, 60}
    assert sum(item.cash.net for item in position.contributions if item.measure == "equity") == Decimal("119.3")
    holding, = confirmed.holdings()
    assert (holding.shares, holding.stock_cost, holding.net_put_premium, holding.adjusted_entry) == (
        60, Decimal("600.3"), Decimal("179.7"), Decimal("7.01"),
    )
    _assert_conservation(confirmed)


def test_ungrouped_entry_uses_opening_cash_and_evidence_cutoff(database, tmp_path):
    user = tmp_path / "user.sqlite"
    statement(database, end=FRIDAY, trades=[
        option("short", MONDAY, "-2", "1.22", put_call="P", commission="-2.0855864"),
        option("buyback", THURSDAY, "1", "1", put_call="P", event="Close"),
        option("long", MONDAY, "1", "2", conid="501", commission="-0.25"),
    ])
    positions = {row.kind: row for row in _load(database, user).positions}
    short = positions["Written put"]
    long = positions["Purchased option"]
    assert short.status == long.status == "Open"
    assert short.remaining_options == {"Short": 1}
    assert short.entry.net == Decimal("241.9144136")
    assert long.entry.net == Decimal("-200.25")
    assert short.open_observations == ((short.account, day(FRIDAY)),)
    assert short.open_observations == long.open_observations


@pytest.mark.parametrize(("close_price", "call_pnl", "wheel_entry"), [
    ("1", Decimal("597"), Decimal("34.3533333333")),
    ("4", Decimal("-303"), Decimal("37.3533333333")),
])
def test_confirmed_covered_call_batch_adjusts_only_the_covered_fifo_shares(
    database, tmp_path, close_price, call_pnl, wheel_entry,
):
    user = tmp_path / "user.sqlite"
    puts = []
    for index, strike in enumerate(("37", "38", "40"), 501):
        conid = str(index)
        puts.extend([
            option(f"put-{conid}", MONDAY, "-1", "2", conid=conid, strike=strike, put_call="P"),
            option(f"assign-{conid}", THURSDAY, "1", "0", conid=conid, strike=strike, put_call="P",
                   event="Assignment", commission="0", positionActionID=conid),
            trade(f"shares-{conid}", THURSDAY, "100", strike, transactionType="BookTrade",
                  notes="A", positionActionID=conid, commission="0"),
        ])
    statement(database, trades=[
        *puts,
        option("call-one", FRIDAY, "-1", "3", conid="601"),
        option("call-two", FRIDAY, "-2", "3", conid="601"),
        option("buyback", NEXT_MONDAY, "3", close_price, conid="601", event="Close"),
        trade("after-close-sale", NEXT_FRIDAY, "-150", "42"),
    ])
    before = _load(database, user, day(NEXT_MONDAY))
    call, = before.covered_calls
    assert (call.shares, call.realised.net, len(call.lots), len(call.parts)) == (300, call_pnl, 3, 2)
    initial, = before.holdings()
    assert initial.covered_call_pnl is None
    assert initial.stock_cost == 11500 and initial.net_put_premium == 597

    save_strategy_decision(user, before.store.revision, call.decision.id, call.decision, covered_call=True)
    confirmed = _load(database, user, day(NEXT_MONDAY))
    holding, = confirmed.holdings()
    assert holding.adjusted_entry == initial.adjusted_entry
    assert holding.covered_call_pnl == call_pnl
    assert holding.wheel_entry.quantize(Decimal(".0000000001")) == wheel_entry
    assert confirmed.analysis == before.analysis and confirmed.performance() == before.performance()
    _assert_conservation(confirmed)

    later = _load(database, user)
    rest, = later.holdings()
    assert later.covered_calls[0].decision.id == call.decision.id
    assert rest.shares == 150 and rest.covered_call_pnl == call_pnl / 2
    assert sum((amount.net for _, amount in later.covered_calls[0].allocations), Decimal(0)) == call_pnl
    save_strategy_decision(user, later.store.revision, call.decision.id, None, covered_call=True)
    assert _load(database, user).holdings()[0].covered_call_pnl is None

    corrected = option("buyback", NEXT_MONDAY, "3", "2", conid="601", event="Close")
    statement(database, trades=[corrected])
    assert not _load(database, user).covered_calls


def test_unassigned_shares_and_competing_calls_do_not_suggest_whole_wheel_pool(database, tmp_path):
    user = tmp_path / "user.sqlite"
    statement(database, trades=[
        option("put", MONDAY, "-1", "2", put_call="P"),
        option("assign", THURSDAY, "1", "0", put_call="P", event="Assignment",
               commission="0", positionActionID="one"),
        trade("shares", THURSDAY, "100", "10", transactionType="BookTrade", notes="A", positionActionID="one"),
        option("write", FRIDAY, "-1", "3", conid="601"),
        option("competing", FRIDAY, "-1", "3", conid="602", clock="11:00:00"),
        option("close", NEXT_MONDAY, "1", "1", conid="601", event="Close"),
    ])
    assert not _load(database, user).covered_calls


@pytest.mark.parametrize("missing", ["premium", "coverage"])
def test_holdings_show_known_stock_cost_with_incomplete_premium_or_coverage(database, tmp_path, missing):
    user = tmp_path / "user.sqlite"
    bad_cash = {"netCash": "0"} if missing == "premium" else {}
    statement(database, account="EARLIER", end=FRIDAY, trades=[
        option("open-1", MONDAY, "-1", "2", put_call="P"),
        option("assign-1", THURSDAY, "1", "0", put_call="P", event="Assignment",
               commission="0", positionActionID="one"),
        trade("shares-1", THURSDAY, "100", "10", transactionType="BookTrade", notes="A", positionActionID="one"),
    ])
    statement(database, account="LATER", trades=[
        option("open-2", MONDAY, "-1", "3", put_call="P", **bad_cash),
        option("assign-2", THURSDAY, "1", "0", put_call="P", event="Assignment",
               commission="0", positionActionID="two"),
        trade("shares-2", THURSDAY, "100", "10", transactionType="BookTrade", notes="A", positionActionID="two"),
        *([trade("unreconciled-sale", NEXT_MONDAY, "-50", "13", netCash="0")] if missing == "coverage" else []),
    ])
    model = _load(database, user)
    holding, = model.holdings()
    assert holding.shares == 200 and holding.stock_cost == 2002
    assert holding.stock_entry == Decimal("10.01")
    assert holding.adjusted_cost is None and holding.adjusted_entry is None
    assert len(holding.cutoffs) == 2 and day(FRIDAY) in holding.cutoffs
    incomplete, = [lot for lot in holding.lots if lot.adjusted_entry is None]
    assert incomplete.row.issues
    assert incomplete.stock_cost == 1001
    assert incomplete.net_put_premium == (None if missing == "premium" else 299)
    assert not model.holdings(underlying="absent") and not model.holdings(currency="GBP")


@pytest.mark.parametrize("missing", [False, True])
def test_purchased_call_exercise_follows_stock_through_full_exit_or_reports_missing_delivery(database, tmp_path, missing):
    user = tmp_path / "user.sqlite"
    stock = [] if missing else [
        trade("shares", THURSDAY, "100", "10", transactionType="BookTrade", notes="Ex", positionActionID="exercise-call"),
        trade("exit", NEXT_FRIDAY, "-100", "13"),
    ]
    statement(database, trades=[
        *_vertical("C", "10", "15", "3", "1"),
        option("exercise", THURSDAY, "-1", "0", strike="10", conid="501", event="Exercise",
               commission="0", positionActionID="exercise-call"),
        option("expiry", NEXT_FRIDAY, "1", "0", strike="15", conid="502", event="Expiry", commission="0"),
        *stock,
    ])
    model = _load(database, user)
    candidate, = model.candidates
    _save(model, user, candidate.decision)
    model = _load(database, user)
    position = _confirmed(model)
    assert position.status == ("Incomplete" if missing else "Completed")
    assert sum(item.cash.net for item in position.contributions if item.measure == "equity") == (0 if missing else 298)
    assert bool(position.stock) is not missing
    _assert_conservation(model)
    if not missing:
        holding = _confirmed(_load(database, user, day(FRIDAY)))
        assert holding.status == "Open" and holding.held_shares == 100


def test_simultaneous_saves_share_a_decision_revision(database, tmp_path):
    user = tmp_path / "user.sqlite"
    statement(database, trades=_vertical())
    model = _load(database, user)
    candidate, = model.candidates

    def save(decision):
        try:
            _save(model, user, decision)
        except StrategyDecisionError as exc:
            return str(exc)
        return "saved"

    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(save, (candidate.decision, replace(candidate.decision, disposition="rejected"))))
    assert outcomes.count("saved") == 1
    assert any("Strategy decisions changed" in outcome for outcome in outcomes)


def test_decisions_follow_stable_evidence_across_each_source_and_reject_stale_edits(sources):
    content = flex(("EXAMPLE", {"Trades": _vertical()}))
    backup(sources.snapshot, ("snapshot.xml", content))
    view = sources.view()

    def model(current):
        return load_management(as_of=day(FRIDAY), ownership_path=sources.user, history=current.history)

    initial = model(view)
    candidate, = initial.candidates
    rejected = replace(candidate.decision, disposition="rejected")
    sources.change_strategy_decision(view.revision, initial.store.revision, rejected.id, rejected)
    updated = model(view)
    assert not updated.candidates and updated.review[0].reason == "Rejected"
    sources.change_strategy_decision(view.revision, updated.store.revision, rejected.id, None)
    current = model(view)
    sources.change_strategy_decision(view.revision, current.store.revision, rejected.id, candidate.decision)
    snapshot_bytes = sources.snapshot.read_bytes()
    sources.select(SourceMode.STANDALONE, view.revision)
    standalone = sources.view()
    with pytest.raises(SourceError, match="source changed"):
        sources.change_strategy_decision(view.revision, current.store.revision, rejected.id, None)
    sources.import_file("other.xml", flex(("OTHER", {"Trades": []})), standalone.revision)
    sources.import_file("fill.xml", content, sources.view().revision)
    assert _confirmed(model(sources.view())).id == rejected.id
    direct = backup(sources.user.with_name("live.sqlite"), ("direct.xml", content))
    direct_bytes = direct.read_bytes()
    sources.select(SourceMode.SONICTAX_DIRECT, sources.view().revision, direct)
    restarted = BrokerSources(sources.snapshot, sources.broker, sources.user)
    assert _confirmed(model(restarted.view())).id == rejected.id
    assert direct.read_bytes() == direct_bytes and sources.snapshot.read_bytes() == snapshot_bytes

    sources.select(SourceMode.STANDALONE, sources.view().revision)
    changed = _vertical(long_price="2")
    sources.import_file("changed.xml", flex(("EXAMPLE", {"Trades": changed})), sources.view().revision)
    stale = model(sources.view())
    assert all(row.evidence != "Investor-confirmed" for row in stale.positions)
    assert "missing, changed" in stale.review[0].reason
    _assert_conservation(stale)
