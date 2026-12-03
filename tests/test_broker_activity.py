from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sqlite3

import pytest

from engine.broker_activity import load_activity
from repository.sonictax_snapshot import (
    SNAPSHOT_PATH,
    USER_DATABASE_PATH,
    SnapshotError,
    _connect_read_only,
    read_transactions,
)


@pytest.fixture
def snapshot(tmp_path):
    path = tmp_path / "snapshot #1.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            PRAGMA user_version = 3;
            CREATE TABLE accounts (id INTEGER PRIMARY KEY, broker TEXT, broker_account_id TEXT);
            CREATE TABLE broker_transactions (
                id INTEGER PRIMARY KEY, account_id INTEGER, kind TEXT,
                identity_namespace TEXT, broker_id TEXT, leg_key TEXT
            );
            CREATE TABLE source_versions (
                id INTEGER PRIMARY KEY, transaction_id INTEGER, attributes_json TEXT, action_id TEXT
            );
            CREATE TABLE imported_files (id INTEGER PRIMARY KEY, original_name TEXT, sha256 TEXT);
            CREATE TABLE statement_occurrences (
                id INTEGER PRIMARY KEY, file_id INTEGER, source_locator TEXT, transaction_id INTEGER, version_id INTEGER
            );
            INSERT INTO accounts VALUES (1, 'IBKR', 'Example A'), (2, 'IBKR', 'Example B');
            INSERT INTO imported_files VALUES (1, 'example.xml', 'fixture-sha'), (2, 'newer.xml', 'other-sha');
        """)
    return path


def add_transaction(path, transaction_id, *versions, account=1, kind="trade", action_id=""):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO broker_transactions VALUES (?, ?, ?, 'transactionID', ?, ?)",
                   (transaction_id, account, kind, f"broker-{transaction_id}", f"leg-{transaction_id}"))
        for index, attrs in enumerate(versions):
            version_id = transaction_id * 10 + index
            db.execute("INSERT INTO source_versions VALUES (?, ?, ?, ?)",
                       (version_id, transaction_id, json.dumps(attrs), action_id))
            db.execute("INSERT INTO statement_occurrences VALUES (?, ?, ?, ?, ?)",
                       (version_id, 1 if index == 0 else 2, f"row-{version_id}", transaction_id, version_id))


def test_single_version_with_repeated_occurrences(snapshot):
    add_transaction(snapshot, 1, {
        "tradeDate": "03-Apr-25", "dateTime": "02-Apr-2512:00:00", "symbol": "DEMO",
        "quantity": "-1.2500", "tradePrice": "9.99990", "currency": "USD",
        "ibCommission": "-0.50", "ibCommissionCurrency": "GBP", "buySell": "SELL",
    })
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("INSERT INTO statement_occurrences VALUES (11, 2, 'repeat-row', 1, 10)")

    activity = load_activity(snapshot)
    row, = activity.rows
    assert (activity.transaction_count, activity.version_count, activity.occurrence_count) == (1, 1, 2)
    assert row.status == "Effective"
    assert (row.day, row.instrument, row.activity) == (date(2025, 4, 3), "DEMO", "Trade · SELL")
    assert (row.quantity, row.price, row.currency, row.commission, row.commission_currency) == (
        "-1.2500", "9.99990", "USD", "-0.50", "GBP",
    )
    assert (row.transaction.namespace, row.transaction.broker_id, row.transaction.leg_key) == (
        "transactionID", "broker-1", "leg-1",
    )
    first, second = row.source.occurrences
    assert (first.file_id, first.file_name, first.file_sha256, first.locator) == (
        1, "example.xml", "fixture-sha", "row-10",
    )
    assert (second.occurrence_id, second.file_id, second.locator) == (11, 2, "repeat-row")


def test_rtn_only_trade_versions_are_equivalent(snapshot):
    add_transaction(snapshot, 1, {"tradePrice": "2", "rtn": "a"}, {"tradePrice": "2", "rtn": "b"})

    activity = load_activity(snapshot)
    row, = activity.rows
    assert activity.unresolved_count == 0
    assert row.status == "Equivalent versions"
    assert row.source.version_id == 10
    assert [source.version_id for source in row.transaction.versions] == [10, 11]


def test_material_correction_retains_both_candidates_without_selecting_latest(snapshot):
    add_transaction(snapshot, 1,
                    {"tradeDate": "2025-01-01", "tradePrice": "2", "rtn": "a"},
                    {"tradeDate": "2025-01-02", "tradePrice": "3", "rtn": "b"})

    activity = load_activity(snapshot)
    assert activity.transaction_count == activity.unresolved_count == 1
    assert activity.version_count == 2
    assert [(row.source.version_id, row.price, row.status) for row in activity.rows] == [
        (11, "3", "Unresolved version"), (10, "2", "Unresolved version"),
    ]
    only_original, = activity.filtered_rows(None, None, date(2025, 1, 1))
    assert only_original.status == "Unresolved version"


def test_distinct_broker_identities_preserve_original_transaction_link(snapshot):
    add_transaction(snapshot, 1, {"quantity": "4"})
    add_transaction(snapshot, 2, {"quantity": "-4", "origTransactionID": "broker-1"})
    activity = load_activity(snapshot)
    assert activity.transaction_count == 2
    linked, original = activity.rows
    assert linked.source.attributes["origTransactionID"] == original.transaction.broker_id
    assert linked.transaction.broker_id != original.transaction.broker_id


def test_coverage_filters_and_missing_optional_values(snapshot):
    add_transaction(snapshot, 1, {"dateTime": "01-Jan-2512:00:00", "amount": "0", "type": "Dividend"}, kind="cash")
    add_transaction(snapshot, 2, {"dateTime": "02-Jan-25 120000", "quantity": "0"}, account=2,
                    kind="corporate_action", action_id="action-2")
    add_transaction(snapshot, 3, {"dateTime": "not a date", "reportDate": "bad date"})

    activity = load_activity(snapshot)
    assert activity.category_counts == {"trade": 1, "cash": 1, "corporate_action": 1}
    assert (activity.first_day, activity.last_day, activity.undated_count) == (date(2025, 1, 1), date(2025, 1, 2), 1)
    assert len(activity.filtered_rows(1, None, None)) == 2
    cash, = activity.filtered_rows(1, date(2025, 1, 1), date(2025, 1, 1))
    assert (cash.instrument, cash.activity, cash.quantity, cash.price, cash.amount, cash.commission) == (
        "", "Cash · Dividend", "", "", "0", "",
    )
    corporate_action, = activity.filtered_rows(2, date(2025, 1, 2), None)
    assert corporate_action.quantity == "0"
    assert corporate_action.source.action_id == "action-2"
    assert not activity.filtered_rows(2, None, date(2025, 1, 1))
    with pytest.raises(ValueError, match="From date"):
        activity.filtered_rows(None, date(2025, 1, 2), date(2025, 1, 1))


def test_empty_snapshot_is_supported(snapshot):
    activity = load_activity(snapshot)
    assert activity.transaction_count == 0
    assert activity.first_day is activity.last_day is None
    assert activity.rows == ()


def test_missing_snapshot_is_not_created(tmp_path):
    missing = tmp_path / "absent.sqlite"
    with pytest.raises(SnapshotError, match="snapshot missing") as raised:
        read_transactions(missing)
    assert str(missing) in str(raised.value)
    assert not missing.exists()


@pytest.mark.parametrize(("change", "message"), [
    ("PRAGMA user_version = 2", "schema version 2"),
    ("PRAGMA user_version = 6", "schema version 6"),
    ("DROP TABLE statement_occurrences", "Missing table statement_occurrences"),
    ("PRAGMA user_version = 5; ALTER TABLE accounts RENAME COLUMN broker TO wrong", "Missing accounts columns broker"),
])
def test_incompatible_schema(snapshot, change, message):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.executescript(change)
    with pytest.raises(SnapshotError, match=message):
        read_transactions(snapshot)


@pytest.mark.parametrize(("change", "message"), [
    ("UPDATE source_versions SET attributes_json = '[]'", "Invalid broker attributes"),
    ("DELETE FROM statement_occurrences", "no statement occurrence"),
    ("DELETE FROM statement_occurrences; DELETE FROM source_versions", "no source version"),
])
def test_incomplete_source_fails_with_context(snapshot, change, message):
    add_transaction(snapshot, 1, {})
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.executescript(change)
    with pytest.raises(SnapshotError, match=message):
        read_transactions(snapshot)


def test_read_only_connection_rejects_writes(snapshot):
    before = snapshot.read_bytes()
    with closing(_connect_read_only(snapshot)) as db:
        for sql in (
            "INSERT INTO accounts VALUES (3, 'IBKR', 'Example C')",
            "DROP TABLE accounts",
            "PRAGMA user_version = 4",
        ):
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                db.execute(sql)
    assert snapshot.read_bytes() == before
    assert list(snapshot.parent.iterdir()) == [snapshot]


def test_rejects_snapshot_with_wal_sidecar(snapshot):
    snapshot.with_name(snapshot.name + "-wal").touch()
    with pytest.raises(SnapshotError, match="sidecar"):
        read_transactions(snapshot)


def test_default_paths_are_independent_of_working_directory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    data = Path(__file__).resolve().parents[1] / "data"
    assert SNAPSHOT_PATH == data / "sonictax.sqlite"
    assert USER_DATABASE_PATH == data / "sonictrade.sqlite"
