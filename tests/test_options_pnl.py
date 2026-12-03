from collections import Counter
from datetime import date
from decimal import Decimal

import pytest

from engine.execution import Cash
from engine.options_pnl import load_options_pnl
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, statement, trade


def option(identifier, day, quantity, price="1", *, expiry=NEXT_FRIDAY, conid="500", underlying="100",
           strike="10", put_call="C", multiplier="100", event="Open", commission="-1", taxes="0",
           clock="10:00:00", **overrides):
    kind, indicator, marker = {
        "Open": ("ExchTrade", "O", ""), "Close": ("ExchTrade", "C", ""),
        "Expiry": ("BookTrade", "C", "Ep"), "Assignment": ("BookTrade", "C", "A"),
        "Exercise": ("BookTrade", "C", "Ex"),
    }[event]
    result = trade(identifier, day, quantity, price, conid=conid, commission=commission, taxes=taxes, clock=clock)
    gross = Decimal(result["proceeds"]) * Decimal(multiplier)
    return dict(
        result, assetCategory="OPT", underlyingConid=underlying, putCall=put_call, expiry=expiry,
        strike=strike, multiplier=multiplier, notes=marker, transactionType=kind, openCloseIndicator=indicator,
        proceeds=str(gross), netCash=str(gross + Decimal(commission) + Decimal(taxes)),
    ) | overrides


def _result(path):
    return load_options_pnl(path, as_of=date(2026, 2, 1))


def _rows(path):
    return {row.transaction.broker_id: row for row in _result(path).events}


def test_fifo_long_short_partial_lots_and_filters(database):
    statement(database, trades=[
        option("long-a", MONDAY, "3", "1", taxes="-0.2"),
        option("short-a", MONDAY, "-2", "4"),
        option("long-b", THURSDAY, "2", "2", commission="-0.5"),
        option("long-part", FRIDAY, "-1", "3", event="Close"),
        option("long-rest", NEXT_MONDAY, "-4", "5", event="Close", commission="0.2"),
        option("short-part", THURSDAY, "1", "1", event="Close"),
        option("short-expire", NEXT_FRIDAY, "1", "0", event="Expiry", commission="0"),
    ])
    result = _result(database)
    rows = {row.transaction.broker_id: row for row in result.events}
    assert [(m.opening.transaction.broker_id, m.quantity) for m in rows["long-rest"].matches] == [
        ("long-a", Decimal(2)), ("long-b", Decimal(2)),
    ]
    assert rows["long-part"].matches[0].opening_cash + rows["long-rest"].matches[0].opening_cash == Cash(
        Decimal(-300), Decimal(-1), Decimal("-0.2"),
    )
    assert sum((match.closing_cash for match in rows["long-rest"].matches), Cash()) == rows["long-rest"].event.cash
    assert rows["short-part"].matches[0].opening.transaction.broker_id == "short-a"
    assert rows["short-expire"].cash.net == Decimal("399.5")
    selected = result.filtered_events(None, date.fromisoformat(NEXT_MONDAY), date.fromisoformat(NEXT_MONDAY))
    assert selected == (rows["long-rest"],)
    assert result.currency_totals(selected)["USD"] == rows["long-rest"].cash
    assert not result.inventory


@pytest.mark.parametrize(("event", "put_call", "opening", "closing", "shares", "premium"), [
    ("Assignment", "P", "-1", "1", "100", "199"),
    ("Assignment", "C", "-1", "1", "-100", "199"),
    ("Exercise", "C", "1", "-1", "100", "-201"),
])
def test_early_assignment_and_exercise_link_share_versions_and_realise_premium(
    database, event, put_call, opening, closing, shares, premium,
):
    statement(database, trades=[
        option("open", MONDAY, opening, "2", put_call=put_call),
        option("event", FRIDAY, closing, "0", event=event, put_call=put_call, commission="0", positionActionID="linked"),
        trade("shares", FRIDAY, shares, "10", transactionType="BookTrade", positionActionID="linked",
              notes="A" if event == "Assignment" else "Ex"),
    ])
    result = _result(database)
    row = next(row for row in result.events if row.kind == event)
    assert row.delivery.transaction.broker_id == "shares"
    assert row.delivery.quantity == 100
    assert row.delivery.source.occurrences
    assert row.cash.net == Decimal(premium)
    assert row.matches[0].closing_cash == Cash()
    assert not result.inventory


@pytest.mark.parametrize("variant", ["missing", "two-fills", "duplicate", "reused", "wrong-marker", "conflict", "nonstandard", "paid"])
def test_unverified_delivery_consumes_quantity_without_posting_premium(database, variant):
    multiplier = "50" if variant == "nonstandard" else "100"
    events = [
        option("open", MONDAY, "-2", "2", put_call="P", multiplier=multiplier),
        option("event", FRIDAY, "1", "0", event="Assignment", put_call="P", multiplier=multiplier,
               commission="-1" if variant == "paid" else "0", positionActionID="linked"),
    ]
    closing = option("close", NEXT_MONDAY, "1", event="Close", put_call="P", multiplier=multiplier)
    shares = trade("shares", FRIDAY, multiplier, "10", transactionType="BookTrade", positionActionID="linked",
                   notes="Ex" if variant == "wrong-marker" else "A")
    if variant == "two-fills":
        events.extend([dict(shares, transactionID="first", quantity="40"), dict(shares, transactionID="second", quantity="60")])
    elif variant != "missing":
        events.append(shares)
    if variant == "duplicate":
        events.append(dict(shares, transactionID="second"))
    if variant == "reused":
        events.extend([
            option("other-open", MONDAY, "-1", put_call="P", conid="501"),
            option("other-event", FRIDAY, "1", "0", event="Assignment", put_call="P", conid="501",
                   commission="0", positionActionID="linked"),
        ])
    statement(database, trades=[*events, closing])
    if variant == "conflict":
        statement(database, trades=[dict(shares, tradePrice="11")])
    rows = _rows(database)
    event = rows["event"]
    assert event.issue.status == "Unresolved share delivery"
    assert event.quantity == 1 and event.matches and event.cash is None
    assert event.delivery is None
    assert rows["close"].cash is not None
    if variant == "reused":
        assert rows["other-event"].issue.status == "Unresolved share delivery"


def test_expiry_requires_zero_cash_on_expiry_day_and_no_inferred_expiry(database):
    statement(database, trades=[
        option("long-open", MONDAY, "1", "2"),
        option("expiry", NEXT_FRIDAY, "-1", "0", event="Expiry", commission="0"),
        option("cash-open", MONDAY, "1", conid="501"),
        option("cash-expiry", NEXT_FRIDAY, "-1", "0", event="Expiry", conid="501"),
        option("missing-expiry", MONDAY, "-1", conid="502"),
        option("early-open", MONDAY, "1", conid="503"),
        option("early-expiry", FRIDAY, "-1", "0", event="Expiry", conid="503", commission="0"),
    ])
    result = _result(database)
    rows = {row.transaction.broker_id: row for row in result.events}
    assert rows["expiry"].cash.net == -201 and rows["expiry"].position == "Long"
    assert rows["cash-expiry"].issue.status == "Unverified cash" and rows["cash-expiry"].quantity == 1
    assert rows["early-expiry"].issue.status == "Unsupported option event"
    assert next(i for i in result.inventory if i.contract.conid == "502").issue.status == "Missing expiry evidence"
    assert not any(i.contract.conid in ("500", "501") for i in result.inventory)


def test_quantity_ambiguity_and_overclose_preserve_other_positions(database):
    statement(database, trades=[
        option("open", MONDAY, "1"),
        option("too-large", FRIDAY, "-2", event="Close"),
        option("later-open", NEXT_MONDAY, "2"),
        option("later-close", NEXT_FRIDAY, "-1", event="Close"),
        option("short", MONDAY, "-1"),
        option("short-close", FRIDAY, "1", event="Close"),
        option("tie-open", MONDAY, "1", conid="501"),
        option("tie-close", MONDAY, "-1", event="Close", conid="501"),
    ])
    rows = _rows(database)
    assert rows["too-large"].issue.status == rows["later-close"].issue.status == "Incomplete opening history"
    assert rows["too-large"].matches == rows["later-close"].matches == ()
    assert rows["short-close"].cash is not None
    assert rows["tie-close"].issue.status == "Ambiguous ordering"


def test_conflicting_versions_unverified_cash_and_missing_coverage(database):
    trade_rows = [
        option("a", MONDAY, "1"), option("a-close", NEXT_MONDAY, "-1", event="Close"),
        option("b", MONDAY, "1", conid="501", netCash="999"),
        option("b-close", NEXT_MONDAY, "-1", conid="501", event="Close"),
        option("c", MONDAY, "1", conid="502"), option("c-close", NEXT_MONDAY, "-1", conid="502", event="Close"),
    ]
    statement(database, trades=trade_rows)
    statement(database, trades=[option("a", MONDAY, "1", "2")])
    statement(database, account="EXAMPLE-2", opened="", trades=[
        option("missing-open", MONDAY, "1"), option("missing-close", NEXT_MONDAY, "-1", event="Close"),
    ])
    rows = _rows(database)
    assert rows["a-close"].issue.status == "Unresolved source version"
    assert len(rows["a-close"].issue.sources) == 2
    assert rows["b-close"].issue.status == "Unverified cash"
    assert rows["b-close"].matches
    assert rows["c-close"].cash is not None
    assert rows["missing-close"].issue.status == "Incomplete opening history"


@pytest.mark.parametrize("altered", [{"proceeds": "99"}, {"ibCommissionCurrency": "GBP"}, {"taxes": ""}])
def test_bad_terminal_cash_is_excluded_but_verified_quantity_is_consumed(database, altered):
    statement(database, trades=[
        option("open", MONDAY, "2"), option("invalid", FRIDAY, "-1", "3", event="Close") | altered,
        option("valid", NEXT_MONDAY, "-1", "4", event="Close"),
    ])
    result = _result(database)
    invalid = next(row for row in result.events if row.transaction.broker_id == "invalid")
    assert invalid.issue.status == "Unverified cash" and invalid.quantity == 1
    assert result.currency_totals(result.events)["USD"].net == Decimal("298.50")
    assert not result.inventory


def test_split_normalises_after_quantity_and_reports_remaining_in_current_terms(database):
    statement(database, trades=[
        option("open", MONDAY, "2", strike="20", expiry="2026-02-20"),
        option("close", NEXT_MONDAY, "-2", "3", strike="10", expiry="2026-02-20", event="Close"),
    ], actions=[{
        "transactionID": "split", "assetCategory": "OPT", "conid": "500", "actionID": "action",
        "dateTime": FRIDAY, "type": "FS", "description": "SPLIT 2 FOR 1", "quantity": "2",
        "amount": "0", "proceeds": "0", "value": "0",
    }])
    result = _result(database)
    close = next(row for row in result.events if row.kind == "Close")
    assert close.adjustment.name == "Broker split"
    assert close.adjustment.before.strike == 20 and close.adjustment.after.strike == 10
    assert close.event.quantity == 2 and close.quantity == 1
    assert close.cash.net == Decimal("498.5")
    remaining, = result.inventory
    assert remaining.quantity == 2 and remaining.contract.strike == 10
    assert remaining.through == date.fromisoformat(NEXT_FRIDAY)


@pytest.mark.parametrize("changes", [
    {"quantity": "1"}, {"amount": "0.01"}, {"dateTime": NEXT_MONDAY}, {"description": "Unclear ratio"},
])
def test_split_rejects_changed_delta_cash_date_or_missing_ratio(database, changes):
    action = {
        "transactionID": "split", "assetCategory": "OPT", "conid": "500", "actionID": "action",
        "dateTime": FRIDAY, "type": "FS", "description": "SPLIT 2 FOR 1", "quantity": "2",
        "amount": "0", "proceeds": "0", "value": "0",
    }
    statement(database, trades=[
        option("open", MONDAY, "2", strike="20"),
        option("close", NEXT_MONDAY, "-4", strike="10", event="Close"),
    ], actions=[action | changes])
    rows = _rows(database)
    assert rows["split"].issue.status == rows["close"].issue.status == "Unresolved contract adjustment"
    assert rows["close"].cash is None


@pytest.mark.parametrize(("variant", "accepted"), [
    ("strike", True), ("underlying-expiry", True), ("both", False), ("deliverable", False),
    ("unclosed", False), ("same-day", False), ("underlying-id-conflict", False),
])
def test_bounded_transition_requires_stable_terms_and_fully_reconciled_balance(database, variant, accepted):
    first = option("open", MONDAY, "-2", underlyingSecurityID="primary")
    if variant == "underlying-expiry":
        last = option("close", NEXT_FRIDAY, "2", "0", underlying="200", event="Expiry", commission="0")
    else:
        last = option("close", MONDAY if variant == "same-day" else FRIDAY, "1" if variant == "unclosed" else "2",
                      strike="9", underlying="200" if variant == "both" else "100",
                      clock="11:00:00", event="Close")
    if variant == "deliverable":
        last["deliverable"] = "Other instrument"
    if variant == "underlying-id-conflict":
        last.update(underlyingConid="200", underlyingSecurityID="conflicting", strike="10")
    statement(database, trades=[first, last])
    row = _rows(database)["close"]
    if accepted:
        assert row.adjustment is not None and row.issue is None and row.cash is not None
        assert row.quantity == 2
    else:
        assert row.issue.status == "Unresolved contract adjustment" and row.cash is None


def test_weekend_evidence_and_account_isolation(database):
    statement(database, end=FRIDAY, trades=[option("open", MONDAY, "1")])
    statement(database, start=NEXT_MONDAY, trades=[option("close", NEXT_MONDAY, "-1", "4", event="Close")])
    statement(database, end=FRIDAY, account="SECOND", trades=[option("open", MONDAY, "1")],
              cash=[{"transactionID": "weekend", "dateTime": "2026-01-10"}])
    statement(database, start=NEXT_MONDAY, account="SECOND", trades=[option("close", NEXT_MONDAY, "-1", "4", event="Close")])
    result = _result(database)
    statuses = Counter(row.issue.status if row.issue else "Verified" for row in result.events if row.kind == "Close")
    assert statuses == {"Verified": 1, "Incomplete opening history": 1}
    row = next(row for row in result.events if row.cash is not None)
    assert len(row.gaps) == 1 and row.gaps[0].earlier.file_sha256 != row.gaps[0].later.file_sha256
    assert result.currency_totals(result.events)["USD"].net == 298
