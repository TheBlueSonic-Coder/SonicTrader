from decimal import Decimal

import pytest

from engine.risk_expiry import expiry_crowding
from engine.options_pnl import load_options_pnl
from repository.sonictax_snapshot import read_history
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, day, statement, trade


def read_crowding(path, date_text, *, currency="USD", account_id=None):
    as_of = day(date_text)
    options = load_options_pnl(path, as_of=as_of)
    return expiry_crowding(options, as_of=as_of, currency=currency, account_id=account_id)


def test_strike_cash_and_expiry_share_use_remaining_quantity_and_verified_identity(database):
    statement(database, trades=[
        option("first", MONDAY, "-3", strike="10", put_call="P", underlying="100", underlyingSymbol="ACME"),
        option("partial", THURSDAY, "1", strike="10", put_call="P", underlying="100", event="Close"),
        option("second", MONDAY, "-1", strike="30", put_call="P", conid="501", underlying="100",
               underlyingSymbol="ACME"),
        option("third", MONDAY, "-1", strike="25", put_call="P", conid="502", underlying="200",
               expiry=NEXT_MONDAY, underlyingSymbol="ACME"),
        option("long", MONDAY, "1", put_call="P", conid="503"),
        option("call", MONDAY, "-1", put_call="C", conid="504"),
        option("non-usd", MONDAY, "-1", put_call="P", conid="505", currency="EUR",
               ibCommissionCurrency="EUR", strike="42"),
    ])

    result = read_crowding(database, FRIDAY)
    assert result.total == Decimal(7500)
    earlier, later = result.buckets
    assert (earlier.expiry, earlier.total) == (day(NEXT_MONDAY), Decimal(2500))
    assert earlier.share.quantize(Decimal(".0001")) == Decimal(".3333")
    assert later.share.quantize(Decimal(".0001")) == Decimal(".6667")
    assert (later.expiry, later.total) == (day(NEXT_FRIDAY), Decimal(5000))
    assert [(part.conid, part.strike_cash, part.contracts) for part in later.underlyings] == [
        ("100", Decimal(5000), Decimal(3)),
    ]
    assert {part.underlying for part in result.positions} == {"100", "200"}
    assert {part.symbol for part in result.positions} == {"ACME"}
    assert not result.partial
    assert read_crowding(database, FRIDAY, currency="EUR").total == Decimal(4200)


def test_expiry_day_is_end_of_day_and_missing_terminal_stays_unknown(database):
    statement(database, trades=[
        option("closed", MONDAY, "-1", put_call="P", expiry=FRIDAY),
        option("exp", FRIDAY, "1", price="0", put_call="P", expiry=FRIDAY, event="Expiry", commission="0"),
        option("missing", MONDAY, "-1", put_call="P", expiry=FRIDAY, conid="501"),
        option("held", MONDAY, "-1", put_call="P", conid="502"),
    ])

    prior = read_crowding(database, THURSDAY)
    assert [(item.expiry, item.total) for item in prior.buckets] == [
        (day(FRIDAY), Decimal(2000)), (day(NEXT_FRIDAY), Decimal(1000)),
    ]
    assert not prior.partial

    expiry_day = read_crowding(database, FRIDAY)
    assert len(expiry_day.positions) == 1 and expiry_day.positions[0].conid == "502"
    assert expiry_day.total == Decimal(1000) and expiry_day.partial
    assert expiry_day.unknown_count == 1 and expiry_day.excluded_count == 0


def test_split_or_unsupported_deliverables_and_unparsed_rows_are_visible(database):
    statement(database, trades=[
        option("excluded-multiplier", MONDAY, "-1", multiplier="50", put_call="P", conid="500"),
        option("excluded-flag", MONDAY, "-1", put_call="P", conid="501", deliverable="Nonstandard"),
        option("unparsed", MONDAY, "-1", put_call="P", conid="502", strike=""),
        option("unparsed-call", MONDAY, "-1", put_call="C", conid="503", strike=""),
        option("unparsed-eur", MONDAY, "-1", put_call="P", conid="504", strike="", currency="EUR"),
        option("standard", MONDAY, "-2", put_call="P", conid="505"),
        option("future", NEXT_MONDAY, "-1", put_call="P", conid="506", strike=""),
    ])

    result = read_crowding(database, FRIDAY)
    assert result.total == Decimal(2000)
    assert result.unknown_count == 1 and result.excluded_count == 2 and result.partial


def test_aggregate_uses_single_common_observation_date_without_carrying_stale_positions(database):
    statement(database, account="COVERED", trades=[option("verified", MONDAY, "-1", put_call="P")])
    statement(database, end=THURSDAY, account="STALE",
              trades=[option("stale", MONDAY, "-5", put_call="P", conid="501")])
    statement(database, start=NEXT_MONDAY, opened=NEXT_MONDAY, account="LATER",
              trades=[option("later", NEXT_MONDAY, "-5", put_call="P", conid="502")])

    result = read_crowding(database, FRIDAY)
    statuses = {row.status: row for row in result.coverage}
    assert result.partial and result.total == Decimal(1000)
    assert statuses["Verified"].through == day(FRIDAY)
    assert statuses["Before opening"].opened == day(NEXT_MONDAY)
    stale = statuses["Unavailable"]
    assert stale.through == day(THURSDAY) and not stale.eligible

    only_stale = read_crowding(database, FRIDAY, account_id=stale.account_id)
    assert only_stale.total is None and only_stale.partial and not only_stale.positions


def test_verified_zero_and_no_observed_accounts_differ(database):
    statement(database, trades=[option("call", MONDAY, "-1", put_call="C")])
    assert read_crowding(database, FRIDAY).total == Decimal(0)

    result = read_crowding(database, FRIDAY, account_id=999)
    assert result.total is None and result.partial and not result.buckets



def test_explicit_unparsed_short_put_is_unknown_even_if_conid_was_used_for_a_call(database):
    statement(database, trades=[
        option("observed-call", MONDAY, "-1", put_call="C"),
        option("contradictory-put", THURSDAY, "-1", put_call="P", strike=""),
    ])

    result = read_crowding(database, FRIDAY)
    assert result.total == Decimal(0) and result.partial
    assert result.unknown_count == 1




def test_empty_account_statement_establishes_verified_zero_when_continuously_covered(database):
    statement(database, account="EMPTY")
    history = read_history(database)
    options = load_options_pnl(history=history, as_of=day(FRIDAY))
    assert not options.coverage

    result = expiry_crowding(options, as_of=day(FRIDAY), currency="USD", statements=history[1])
    assert result.total == Decimal(0) and not result.partial
    account, = result.coverage
    assert account.eligible and account.through == day(FRIDAY)


@pytest.mark.parametrize("has_equity_execution", [False, True])
def test_unmatched_option_transfer_does_not_establish_zero_inventory(database, has_equity_execution):
    trades = [trade("stock", MONDAY, "1", "20")] if has_equity_execution else []
    statement(database, account="TRANSFER", trades=trades, transfers=[{
        "transactionID": "identified-option-transfer", "date": MONDAY, "assetCategory": "OPT",
        "conid": "777", "quantity": "1", "direction": "IN",
    }])
    history = read_history(database)
    options = load_options_pnl(history=history, as_of=day(FRIDAY))

    result = expiry_crowding(options, as_of=day(FRIDAY), currency="USD", statements=history[1])
    assert result.total == Decimal(0) and result.partial and result.unknown_count == 1
