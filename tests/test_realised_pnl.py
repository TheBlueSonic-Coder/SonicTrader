from contextlib import closing
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
import sqlite3
from xml.etree import ElementTree as ET

import pytest

from engine.realised_pnl import Cash, load_realised_pnl
from engine.statement_coverage import assess_coverage
from repository.sonictax_snapshot import SnapshotError, Statement, StatementRef, read_history


def day(value):
    return date.fromisoformat(value)


MONDAY = "2026-01-05"
THURSDAY = "2026-01-08"
FRIDAY = "2026-01-09"
NEXT_MONDAY = "2026-01-12"
NEXT_FRIDAY = "2026-01-16"
SECTION_ROWS = {
    "Trades": ("Trade", "trade", "EXECUTION"),
    "CashTransactions": ("CashTransaction", "cash", "DETAIL"),
    "CorporateActions": ("CorporateAction", "corporate_action", "DETAIL"),
    "Transfers": ("Transfer", "", "TRANSFER"),
}


def trade(identifier, date, quantity, price, *, conid="100", currency="USD", commission="-1",
          taxes="0", clock="10:00:00", **overrides):
    q, price = Decimal(quantity), Decimal(price)
    proceeds = -q * price
    return {
        "transactionID": identifier, "assetCategory": "STK", "conid": conid, "symbol": f"DEMO{conid}",
        "tradeDate": date, "dateTime": f"{date}T{clock}", "buySell": "BUY" if q > 0 else "SELL",
        "openCloseIndicator": "O" if q > 0 else "C", "transactionType": "ExchTrade", "notes": "",
        "quantity": str(q), "tradePrice": str(price), "currency": currency, "ibCommissionCurrency": currency,
        "proceeds": str(proceeds), "ibCommission": commission, "taxes": taxes,
        "netCash": str(proceeds + Decimal(commission) + Decimal(taxes)), **overrides,
    }


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript("""
            PRAGMA user_version = 3;
            CREATE TABLE accounts (id INTEGER PRIMARY KEY, broker TEXT, broker_account_id TEXT UNIQUE);
            CREATE TABLE broker_transactions (
                id INTEGER PRIMARY KEY, account_id INTEGER, kind TEXT, identity_namespace TEXT,
                broker_id TEXT, leg_key TEXT, UNIQUE(account_id, kind, broker_id, leg_key)
            );
            CREATE TABLE source_versions (
                id INTEGER PRIMARY KEY, transaction_id INTEGER, attributes_json TEXT, action_id TEXT,
                UNIQUE(transaction_id, attributes_json, action_id)
            );
            CREATE TABLE imported_files (id INTEGER PRIMARY KEY, original_name TEXT, sha256 TEXT, xml BLOB);
            CREATE TABLE statement_occurrences (
                id INTEGER PRIMARY KEY, file_id INTEGER, source_locator TEXT, transaction_id INTEGER, version_id INTEGER
            );
        """)
    return path


def statement(path, start=MONDAY, end=NEXT_FRIDAY, *, account="EXAMPLE", opened=MONDAY, closed=None,
              trades=(), cash=(), actions=(), transfers=(), omit_transfers=False, funds=(), base_currency="",
              open_positions=()):
    root = ET.Element("FlexQueryResponse", type="AF")
    wrapper = ET.SubElement(root, "FlexStatements", count="1")
    root_statement = ET.SubElement(wrapper, "FlexStatement", accountId=account, fromDate=start, toDate=end)
    lifecycle = {} if closed is None else {"dateClosed": closed}
    ET.SubElement(root_statement, "AccountInformation", accountId=account, dateOpened=opened, currency=base_currency,
                  **lifecycle)
    if open_positions:
        section = ET.SubElement(root_statement, "OpenPositions", count=str(len(open_positions)))
        for attrs in open_positions:
            ET.SubElement(section, "OpenPosition", dict(attrs, accountId=account))
    if funds:
        section = ET.SubElement(root_statement, "StmtFunds")
        for attrs in funds:
            ET.SubElement(section, "StatementOfFundsLine", dict(attrs, accountId=account))
    pending_occurrences = []
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("INSERT OR IGNORE INTO accounts VALUES (NULL, 'IBKR', ?)", (account,))
        account_id, = connection.execute("SELECT id FROM accounts WHERE broker_account_id = ?", (account,)).fetchone()
        for (section_name, (tag, kind, level)), rows in zip(SECTION_ROWS.items(), (trades, cash, actions, transfers)):
            if section_name == "Transfers" and omit_transfers:
                continue
            section = ET.SubElement(root_statement, section_name)
            for index, attrs in enumerate(rows, 1):
                attrs = dict(attrs, accountId=account, levelOfDetail=level)
                ET.SubElement(section, tag, attrs)
                if not kind:
                    continue
                identifier = attrs["transactionID"]
                leg = identifier if kind == "corporate_action" else ""
                action = attrs.get("actionID", "") if kind == "corporate_action" else ""
                connection.execute(
                    "INSERT OR IGNORE INTO broker_transactions VALUES (NULL, ?, ?, 'transactionID', ?, ?)",
                    (account_id, kind, identifier, leg),
                )
                transaction_id, = connection.execute(
                    "SELECT id FROM broker_transactions WHERE account_id=? AND kind=? AND broker_id=? AND leg_key=?",
                    (account_id, kind, identifier, leg),
                ).fetchone()
                version = (transaction_id, json.dumps(attrs, sort_keys=True), action)
                connection.execute("INSERT OR IGNORE INTO source_versions VALUES (NULL, ?, ?, ?)", version)
                version_id, = connection.execute(
                    "SELECT id FROM source_versions WHERE transaction_id=? AND attributes_json=? AND action_id=?", version,
                ).fetchone()
                locator = f"/FlexQueryResponse/FlexStatements/FlexStatement[1]/{section_name}/{tag}[{index}]"
                pending_occurrences.append((locator, transaction_id, version_id))
        data = ET.tostring(root, encoding="utf-8")
        file_id = connection.execute(
            "INSERT INTO imported_files VALUES (NULL, 'fixture.xml', ?, ?)", (sha256(data).hexdigest(), data),
        ).lastrowid
        connection.executemany(
            "INSERT INTO statement_occurrences VALUES (NULL, ?, ?, ?, ?)",
            ((file_id, *occurrence) for occurrence in pending_occurrences),
        )
    return file_id


def test_fifo_multiple_lots_partial_costs_filters_and_exact_conservation(database):
    statement(database, trades=[
        trade("buy-a", MONDAY, "3", "10", taxes="-0.20"),
        trade("buy-b", "2026-01-06", "2", "14", commission="-0.50"),
        trade("sale-a", "2026-01-07", "-1", "15", commission="-0.30"),
        trade("sale-b", THURSDAY, "-4", "20", commission="0.15", taxes="-0.10"),
    ])
    result = load_realised_pnl(database)
    second, first = result.sales
    assert first.issue is second.issue is None
    assert first.matches[0].buy.transaction.broker_id == "buy-a"
    assert [(match.buy.transaction.broker_id, match.quantity) for match in second.matches] == [
        ("buy-a", Decimal(2)), ("buy-b", Decimal(2)),
    ]
    assert first.matches[0].buy_cash + second.matches[0].buy_cash == Cash(
        Decimal("-30"), Decimal("-1"), Decimal("-0.20"),
    )
    assert second.matches[0].sale_cash + second.matches[1].sale_cash == second.fill.cash
    expected = Cash(Decimal("37"), Decimal("-1.65"), Decimal("-0.30"))
    assert result.currency_totals(result.sales) == {"USD": expected}
    assert expected.net == Decimal("35.05")
    assert result.filtered_sales(None, day(THURSDAY), day(THURSDAY)) == (second,)
    assert result.filtered_sales(999, None, None) == ()
    assert first.matches[0].buy.source.occurrences[0].file_sha256
    with pytest.raises(ValueError, match="From date"):
        result.filtered_sales(None, day(THURSDAY), day(MONDAY))


def test_same_side_tie_uses_broker_identity_and_mixed_side_is_ambiguous(database):
    statement(database, trades=[
        trade("z-buy", MONDAY, "1", "20"), trade("a-buy", MONDAY, "1", "10"),
        trade("sale", FRIDAY, "-1", "50"),
        trade("tied-buy", NEXT_MONDAY, "1", "30"), trade("tied-sell", NEXT_MONDAY, "-1", "40"),
        trade("later-sell", NEXT_FRIDAY, "-1", "50"),
    ])
    later, tied, sale = load_realised_pnl(database).sales
    assert sale.matches[0].buy.transaction.broker_id == "a-buy"
    assert tied.issue.status == later.issue.status == "Ambiguous ordering"
    assert len(tied.issue.sources) == 2
    assert tied.cash is later.cash is None


def test_separate_currencies_accounts_and_currency_changes(database):
    statement(database, trades=[
        trade("buy", MONDAY, "2", "10"), trade("sale", FRIDAY, "-1", "20"),
        trade("currency-switch", NEXT_MONDAY, "-1", "30", currency="GBP"),
        trade("short", "2026-01-06", "-1", "10", conid="201", openCloseIndicator="O"),
        trade("short-cover", "2026-01-07", "1", "10", conid="201", openCloseIndicator="C"),
    ])
    statement(database, account="EXAMPLE-2", trades=[
        trade("buy", MONDAY, "1", "10", currency="GBP"), trade("sale", FRIDAY, "-1", "20", currency="GBP"),
        trade("other-account", FRIDAY, "-1", "30", conid="303"),
    ])
    result = load_realised_pnl(database)
    assert {key: cash.net for key, cash in result.currency_totals(result.sales).items()} == {
        "GBP": Decimal("8"), "USD": Decimal("6.50"),
    }
    issues = {sale.transaction.broker_id: sale.issue.status for sale in result.sales if sale.issue}
    assert issues == {
        "currency-switch": "Currency change", "other-account": "Incomplete opening history",
    }
    assert next(sale for sale in result.sales if sale.transaction.broker_id == "short-cover").cash.net == -2
    assert all(sale.transaction.broker_id != "short" for sale in result.sales)


def test_conflict_transfer_and_action_scope_preserves_earlier_and_independent_sales(database):
    original = trade("conflict", NEXT_MONDAY, "1", "10", conid="303")
    statement(database, trades=[
        trade("buy", MONDAY, "3", "10"), trade("safe", FRIDAY, "-1", "20"),
        trade("transfer-blocked", NEXT_FRIDAY, "-1", "20"),
        trade("buy-2", MONDAY, "2", "10", conid="202"), trade("action-blocked", NEXT_FRIDAY, "-1", "20", conid="202"),
        trade("buy-3", MONDAY, "2", "10", conid="303"), original,
        trade("conflict-blocked", NEXT_FRIDAY, "-1", "20", conid="303"),
        trade("buy-4", MONDAY, "1", "10", conid="404"), trade("independent", NEXT_FRIDAY, "-1", "20", conid="404"),
    ], actions=[
        {"transactionID": "action", "assetCategory": "STK", "conid": "202", "actionID": "group", "dateTime": NEXT_MONDAY},
    ], transfers=[
        {"transactionID": "move", "assetCategory": "STK", "conid": "100", "date": NEXT_MONDAY},
    ])
    statement(database, trades=[trade("conflict", NEXT_MONDAY, "1", "11", conid="303")])
    result = load_realised_pnl(database)
    found = {sale.transaction.broker_id: sale for sale in result.sales}
    assert found["transfer-blocked"].issue.status == "Transfer"
    assert found["action-blocked"].issue.status == "Corporate action"
    assert found["conflict-blocked"].issue.status == "Unresolved source version"
    assert len(found["conflict-blocked"].issue.sources) == 2
    assert found["safe"].cash and found["independent"].cash
    assert result.currency_totals(result.sales)["USD"].net == Decimal("16.666666666666666667")


def test_missing_opening_or_unreconciled_fill_never_releases_a_partial_sale(database):
    statement(database, trades=[
        trade("buy", MONDAY, "2", "10"), trade("too-large", FRIDAY, "-3", "20"),
        trade("replenish", NEXT_MONDAY, "3", "10"), trade("later", NEXT_FRIDAY, "-1", "20"),
        trade("wrong-cash", MONDAY, "1", "10", conid="200", netCash="999"),
        trade("sale", FRIDAY, "-1", "20", conid="200"),
    ])
    statement(database, account="UNKNOWN-START", opened="", trades=[
        trade("other-buy", MONDAY, "1", "10"), trade("unknown", FRIDAY, "-1", "20"),
    ])
    result = load_realised_pnl(database)
    found = {sale.transaction.broker_id: sale for sale in result.sales}
    assert {identifier: sale.issue.status for identifier, sale in found.items()} == {
        "later": "Incomplete opening history", "too-large": "Incomplete opening history",
        "sale": "Unsupported execution", "unknown": "Incomplete opening history",
    }
    assert all(sale.cash is None and not sale.matches for sale in found.values())
    assert not result.currency_totals(result.sales)


def test_verified_weekend_keeps_both_statement_refs_and_accepts_rtn_only_version(database):
    opening = trade("buy", MONDAY, "1", "10")
    first = statement(database, end=FRIDAY, trades=[dict(opening, rtn="old")])
    second = statement(database, start=NEXT_MONDAY, trades=[trade("sale", NEXT_MONDAY, "-1", "20")])
    statement(database, end=FRIDAY, trades=[dict(opening, rtn="new")])
    sale, = load_realised_pnl(database, as_of=day(NEXT_FRIDAY)).sales
    gap, = sale.gaps
    assert sale.cash.net == Decimal("8")
    assert (gap.start, gap.end) == (day("2026-01-10"), day("2026-01-11"))
    assert (gap.earlier.file_id, gap.later.file_id) == (first, second)
    assert gap.earlier.file_sha256 != gap.later.file_sha256


@pytest.mark.parametrize("kind", ["cash", "trade", "action", "transfer", "unresolved", "undated"])
def test_weekend_activity_or_unresolved_evidence_contradicts_empty_gap(database, kind):
    options = {}
    saturday = "2026-01-10"
    first = [trade("buy", MONDAY, "1", "10")]
    cash = {"transactionID": "cash-1", "dateTime": saturday}
    if kind == "trade":
        first.append(trade("other", saturday, "1", "20", conid="202"))
    elif kind == "action":
        options["actions"] = [{"transactionID": "action", "actionID": "event", "assetCategory": "OPT", "dateTime": saturday}]
    elif kind == "transfer":
        options["transfers"] = [{"transactionID": "move", "assetCategory": "CASH", "date": saturday}]
    else:
        options["cash"] = [dict(cash, dateTime="" if kind == "undated" else saturday)]
    statement(database, end=FRIDAY, trades=first, **options)
    statement(database, start=NEXT_MONDAY, trades=[trade("sale", NEXT_MONDAY, "-1", "20")],
              cash=[dict(cash, dateTime=NEXT_MONDAY)] if kind == "unresolved" else [])
    sale, = load_realised_pnl(database, as_of=day(NEXT_FRIDAY)).sales
    assert sale.issue.status == "Incomplete opening history"
    assert sale.cash is None and not sale.gaps


def _period(first, last, identity):
    return Statement(1, first, last, MONDAY, True, StatementRef(identity, "fixture", str(identity), "statement"), ())


def test_weekend_period_is_clipped_to_requested_end():
    first = _period(MONDAY, FRIDAY, 1)
    later = _period(NEXT_MONDAY, NEXT_FRIDAY, 2)
    coverage = assess_coverage([first, later], set(), day("2026-01-10"), day(NEXT_FRIDAY))
    gap, = coverage.gaps
    assert gap.start == gap.end == day("2026-01-10")
    assert (gap.earlier, gap.later) == (first.source, later.source)


@pytest.mark.parametrize(("first_end", "later_start", "as_of", "through", "expected_end"), [
    (FRIDAY, "2026-01-13", NEXT_FRIDAY, NEXT_FRIDAY, FRIDAY),  # mixed gap
    (NEXT_MONDAY, "2026-01-14", NEXT_FRIDAY, NEXT_FRIDAY, NEXT_MONDAY),  # weekday
    (FRIDAY, NEXT_MONDAY, "2026-01-11", "2026-01-11", FRIDAY),  # later statement not begun
    (FRIDAY, None, NEXT_FRIDAY, "2026-01-11", FRIDAY),  # trailing weekend
])
def test_nonqualifying_gaps_do_not_extend_coverage(first_end, later_start, as_of, through, expected_end):
    periods = [_period(MONDAY, first_end, 1)]
    if later_start:
        periods.append(_period(later_start, NEXT_FRIDAY, 2))
    coverage = assess_coverage(periods, set(), day(through), day(as_of))
    assert coverage.through == day(expected_end)
    assert not coverage.gaps


def test_leading_weekend_and_absent_transfer_section_do_not_prove_opening(database):
    statement(database, start=NEXT_MONDAY, end=NEXT_FRIDAY, opened="2026-01-10", trades=[
        trade("buy", NEXT_MONDAY, "1", "10"), trade("sale", NEXT_FRIDAY, "-1", "20"),
    ])
    statement(database, account="OMITTED", omit_transfers=True, trades=[
        trade("buy", MONDAY, "1", "10"), trade("sale", FRIDAY, "-1", "20"),
    ])
    result = load_realised_pnl(database)
    assert all(sale.issue.status == "Incomplete opening history" for sale in result.sales)


@pytest.mark.parametrize(("change", "message"), [
    ("UPDATE imported_files SET sha256='wrong'", "does not match its SHA-256"),
    ("UPDATE statement_occurrences SET source_locator='bad' WHERE id=2", "differs from the XML"),
    ("DELETE FROM statement_occurrences WHERE id=2", "has no statement occurrence"),
    ("UPDATE source_versions SET attributes_json='{}' WHERE id=2", "differs from the XML"),
])
def test_source_validation_rejects_missing_changed_or_mislabelled_xml(database, change, message):
    statement(database, trades=[trade("buy", MONDAY, "1", "10"), trade("sell", FRIDAY, "-1", "20")])
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(change)
    before = database.read_bytes()
    with pytest.raises(SnapshotError, match=message):
        read_history(database)
    assert database.read_bytes() == before
