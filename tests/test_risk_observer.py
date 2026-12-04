from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from engine.risk_observer import observe_risk
from repository.ibkr_api import AccountBook, Instrument


@pytest.fixture
def connection():
    moment = datetime(2026, 12, 4, 11, tzinfo=timezone.utc)
    stock = Instrument(100, "STK", "DEMO", "USD", "", "", "", "")
    option = Instrument(200, "OPT", "DEMO PUT", "USD", "20261204", "P", "30", "100")
    book = AccountBook(
        accounts=("DEMO1", "DEMO2"), positions_complete=True, summary_complete=True,
        positions={
            ("DEMO1", 100): (stock, Decimal("120"), moment),
            ("DEMO2", 100): (stock, Decimal("25"), moment),
            ("DEMO1", 200): (option, Decimal("-2"), moment),
        },
        balances={
            ("DEMO1", "$LEDGER-SettledCash", "USD"): (Decimal("14000"), moment),
            ("DEMO1", "SettledCash", "USD"): (Decimal("13500"), moment),
            ("DEMO1", "AvailableFunds", "USD"): (Decimal("27000"), moment),
            ("DEMO1", "ExcessLiquidity", "USD"): (Decimal("22000"), moment),
            ("DEMO1", "$LEDGER-SettledCash", "All"): (Decimal("90000"), moment),
            ("All", "$LEDGER-SettledCash", "USD"): (Decimal("80000"), moment),
            ("DEMO1", "$LEDGER-SettledCash", "EUR"): (Decimal("5"), moment),
            ("DEMO2", "$LEDGER-SettledCash", "USD"): (Decimal("100"), moment),
        },
    )
    return SimpleNamespace(book=book, connection_status="Connected", account_status="Synchronized", sync_time=moment)


def test_scoped_read_only_observation_keeps_settlement_and_margin_facts_separate(connection):
    assert observe_risk(connection, underlying="100").status == "Select broker account"
    result = observe_risk(connection, account="DEMO1", underlying="100")
    assert result.exact_shares == Decimal(120)
    assert {(row.label, row.currency, row.amount) for row in result.cash} == {
        ("Settled cash (currency ledger)", "USD", Decimal(14_000)),
        ("Settled cash (currency ledger)", "EUR", Decimal(5)),
        ("Settled cash (account summary)", "USD", Decimal(13_500)),
        ("Available funds (broker)", "USD", Decimal(27_000)),
        ("Excess liquidity (broker)", "USD", Decimal(22_000)),
    }
    assert observe_risk(connection, account="DEMO1", underlying="200").exact_shares is None
    assert observe_risk(connection, account="DEMO1", underlying="101").exact_shares is None
    assert observe_risk(connection, account="DEMO2", underlying="100").exact_shares == 25


@pytest.mark.parametrize("status", ["Synchronizing", "Stale", "Incomplete", "Disconnected"])
def test_incomplete_observer_never_retains_previous_facts(connection, status):
    connection.account_status = status
    result = observe_risk(connection, account="DEMO1", underlying="101")
    assert result.status == status
    assert result.exact_shares is None and not result.cash


def test_synchronized_label_is_insufficient_without_both_end_markers(connection):
    connection.book.positions_complete = False
    assert observe_risk(connection, account="DEMO1", underlying="101").exact_shares is None
    connection.book.positions_complete = True
    connection.book.summary_complete = False
    assert not observe_risk(connection, account="DEMO1", underlying="100").cash


def test_paper_positions_and_cash_never_enter_the_risk_observer(connection):
    paper = "DU1234567"
    connection.book.accounts = (paper,)
    connection.book.positions[(paper, 100)] = connection.book.positions[("DEMO1", 100)]
    connection.book.balances[(paper, "AvailableFunds", "USD")] = (Decimal("999999"), connection.sync_time)
    paper_only = observe_risk(connection, account=paper, underlying="100")
    assert paper_only.status == "Paper session"
    assert not paper_only.accounts and paper_only.exact_shares is None and not paper_only.cash

    connection.book.summary_complete = False
    assert observe_risk(connection, underlying="100").status == "Paper session"
    connection.book.summary_complete = True
    connection.book.accounts = (paper, "DEMO2")
    mixed = observe_risk(connection, underlying="100")
    assert mixed.status == "Select broker account" and mixed.accounts == ("DEMO2",)
    assert observe_risk(connection, account=paper, underlying="100").status == "Paper session"
    assert observe_risk(connection, account="DEMO2", underlying="100").exact_shares == 25
