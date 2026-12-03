from decimal import Decimal

from engine.equity_holdings import load_equity_workspace
from engine.realised_pnl import load_realised_pnl
from engine.strategy_management import load_management
from repository.sonictax_snapshot import read_history
from repository.strategy_decisions import save_strategy_decision
from test_equity_movements import _confirm, _legs, _stock_action
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, day, statement, trade


def test_mixed_lots_and_short_partial_cover_preserve_existing_results(database, tmp_path):
    user = tmp_path / "user.sqlite"
    cutoff = day(NEXT_FRIDAY)
    statement(database, trades=[
        option("put", MONDAY, "-1", "2", put_call="P"),
        option("assignment", THURSDAY, "1", "0", put_call="P", event="Assignment",
               commission="0", positionActionID="assignment"),
        trade("assigned", THURSDAY, "100", "10", transactionType="BookTrade", notes="A",
              positionActionID="assignment", commission="0"),
        option("call", FRIDAY, "-1", "3", conid="501"),
        option("call-close", NEXT_MONDAY, "1", "1", conid="501", event="Close"),
        trade("purchase", NEXT_FRIDAY, "20", "15", commission="0", clock="11:00:00"),
        trade("sale", NEXT_FRIDAY, "-40", "14", clock="12:00:00"),
        trade("short", MONDAY, "-5", "20", conid="200", openCloseIndicator="O"),
        trade("cover", THURSDAY, "2", "16", conid="200", openCloseIndicator="C"),
    ])
    history = read_history(database)
    original = load_management(history=history, as_of=cutoff, ownership_path=user)
    candidate, = original.covered_calls
    before, realised = load_equity_workspace(history=history, as_of=cutoff, ownership_path=user)
    assert realised == load_realised_pnl(history=history, as_of=cutoff, ownership_path=user)
    long, short = before.balances
    assert (long.shares, long.opening_amount, long.average_entry) == (80, 900, Decimal("11.25"))
    assert [(lot.fill.transaction.broker_id, lot.remaining) for lot in long.lots] == [("purchase", 20), ("assigned", 60)]
    assert (long.wheel.shares, long.wheel.net_put_premium, long.wheel.wheel_entry) == (60, Decimal("119.4"), None)
    assert (short.short, short.shares, short.opening_amount, short.average_entry) == (True, 3, Decimal("59.4"), Decimal("19.8"))

    save_strategy_decision(user, original.store.revision, candidate.decision.id, candidate.decision, covered_call=True)
    after, new_realised = load_equity_workspace(history=history, as_of=cutoff, ownership_path=user)
    latest = load_management(history=history, as_of=cutoff, ownership_path=user)
    adjusted, unchanged_short = after.balances
    wheel, = latest.holdings(account=adjusted.account)
    assert adjusted.wheel == wheel and adjusted.wheel.wheel_entry == Decimal("6.03")
    assert (adjusted.lots, unchanged_short, new_realised) == (long.lots, short, realised)
    assert latest.performance() == original.performance()


def test_transfer_split_aliases_and_later_blocker_use_recorded_fifo_balance(database, tmp_path):
    user = tmp_path / "user.sqlite"
    out, incoming = _legs(when=THURSDAY)
    statement(database, account="DONOR", transfers=[out], trades=[trade("purchase", MONDAY, "10", "12", commission="0")])
    statement(database, account="RECEIVER", transfers=[incoming], actions=[
        _stock_action("split-out", "FS", "100", "-4", description="SPLIT 2 FOR 1"),
        _stock_action("split-in", "FS", "101", "8", description="SPLIT 2 FOR 1"),
    ], trades=[trade("unreconciled-close", NEXT_MONDAY, "-2", "8", conid="101", netCash="0")])
    _confirm(user)
    data, _ = load_equity_workspace(history=read_history(database), as_of=day(NEXT_FRIDAY), ownership_path=user)
    rows = {data.accounts[row.account]: row for row in data.balances}
    donor, receiver = rows["IBKR · DONOR"], rows["IBKR · RECEIVER"]
    assert (donor.shares, donor.opening_amount, donor.through, donor.issue) == (6, 72, day(NEXT_FRIDAY), None)
    assert (receiver.shares, receiver.opening_amount, receiver.average_entry, receiver.through) == (8, 48, 6, day(NEXT_MONDAY))
    assert receiver.issue is not None
    assert receiver.members == {(receiver.account, "100"), (receiver.account, "101")}
    assert data.identity.expand({(donor.account, "100")}) == {(donor.account, "100")}
    assert [item.kind for item in receiver.lots[0].movements] == ["Transfer", "Split"]
