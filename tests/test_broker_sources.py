from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import fields, is_dataclass
from datetime import date
import sqlite3
import subprocess
import sys
from threading import Event
from xml.etree import ElementTree as ET

import pytest

from engine.broker_activity import load_activity
from engine.broker_sources import BrokerSources, SourceError, SourceMode, latest_verified_coverage
from engine.dashboard import load_dashboard
from engine.equity_holdings import load_equity_workspace
from engine.income import load_income
from engine.options_pnl import load_options_pnl
from engine.realised_pnl import load_realised_pnl
from engine.statement_coverage import DateRange
from engine.strategies import load_performance_replays, load_strategies
from repository.broker_import import import_flex_bytes
from repository.flex_parser import FlexParseError
from repository.sonictax_snapshot import (
    BrokerTransaction, Occurrence, SnapshotError, SourceVersion, StatementRef, broker_key, read_history,
    read_transactions, reference_key, version_key,
)
from repository.transfer_ownership import Ownership, load_ownership, save_ownership
from repository.user_store import SourceSettings, load_source_settings
from test_equity_movements import PAIR, _legs, _stock_action
from test_income import cash
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, day, trade


AS_OF = day(NEXT_FRIDAY)


def flex(*statements):
    root = ET.Element('FlexQueryResponse', type='AF')
    container = ET.SubElement(root, 'FlexStatements', count=str(len(statements)))
    for account, options in statements:
        statement = ET.SubElement(container, 'FlexStatement', accountId=account,
                                  fromDate=options.get('start', MONDAY), toDate=options.get('end', NEXT_FRIDAY))
        ET.SubElement(statement, 'AccountInformation', accountId=account, dateOpened=MONDAY, currency='USD')
        for section, tag, level in (('Trades', 'Trade', 'EXECUTION'), ('CashTransactions', 'CashTransaction', 'DETAIL'),
                                    ('CorporateActions', 'CorporateAction', 'DETAIL'), ('Transfers', 'Transfer', 'TRANSFER')):
            rows = options.get(section, ())
            parent = ET.SubElement(statement, section, count=str(len(rows)))
            for row in rows:
                ET.SubElement(parent, tag, dict(row, accountId=account, levelOfDetail=level))
        if options.get('OpenPositions'):
            positions = ET.SubElement(statement, 'OpenPositions', count='1')
            ET.SubElement(positions, 'OpenPosition', accountId=account, position='1', currency='USD')
    return ET.tostring(root, encoding='utf-8')


@pytest.fixture
def sources(tmp_path):
    return BrokerSources(tmp_path / 'sonictax.sqlite', tmp_path / 'broker.sqlite', tmp_path / 'sonictrade.sqlite')


def backup(path, *files):
    for name, content in files:
        import_flex_bytes(path, content, name)
    with closing(sqlite3.connect(path)) as db:
        db.execute('PRAGMA application_id = 0')
    return path


def add_prepared_evidence(path, schema_version):
    # Represent the additive schema without running the upstream migration in the test suite.
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript('''
            CREATE TABLE flex_statements (
                file_id INTEGER REFERENCES imported_files(id), statement_index INTEGER,
                attributes_json TEXT, sections_json TEXT, primary_rows_json TEXT,
                PRIMARY KEY (file_id, statement_index)
            ) WITHOUT ROWID;
            CREATE TABLE flex_supporting_rows (
                file_id INTEGER, statement_index INTEGER, row_index INTEGER, source_locator TEXT,
                kind TEXT, tag TEXT, attributes_json TEXT,
                FOREIGN KEY (file_id, statement_index) REFERENCES flex_statements(file_id, statement_index),
                PRIMARY KEY (file_id, statement_index, row_index)
            ) WITHOUT ROWID;
            CREATE TABLE flex_evidence_proofs (
                file_id INTEGER PRIMARY KEY REFERENCES imported_files(id), projection_sha256 TEXT
            );
            INSERT INTO flex_statements SELECT id, 1, '{}', '{}', '[]' FROM imported_files;
            INSERT INTO flex_supporting_rows
                SELECT file_id, 1, 1, '/synthetic/order', 'order', 'Order', '{"ibOrderID":"extra"}'
                FROM flex_statements;
            INSERT INTO flex_evidence_proofs SELECT id, sha256 FROM imported_files;
        ''')
        if schema_version == 5:
            db.execute('CREATE UNIQUE INDEX flex_statement_reference ON flex_statements(file_id, statement_index)')
        db.execute(f'PRAGMA user_version = {schema_version}')


@pytest.mark.parametrize('legacy_user', [False, True])
def test_upgrade_adopts_preplaced_snapshot_and_preserves_ownership(sources, legacy_user):
    backup(sources.snapshot, ('backup.xml', flex(('DONOR', {}))))
    ownership = Ownership(PAIR, day(MONDAY), AS_OF)
    if legacy_user:
        save_ownership(ownership, sources.user)
    original = sources.snapshot.read_bytes()
    view = sources.view()
    assert view.mode is SourceMode.SONICTAX and not view.error and not view.empty
    assert load_source_settings(sources.user) == SourceSettings('sonictax')
    assert load_ownership(sources.user) == ({PAIR: ownership} if legacy_user else {})
    assert sources.snapshot.read_bytes() == original
    assert not sources.broker.exists()


def test_fresh_setup_switch_restart_and_unavailable_source(sources):
    view = sources.view()
    assert view.mode is None and not sources.user.exists()
    with pytest.raises(SnapshotError, match='snapshot missing'):
        sources.select(SourceMode.SONICTAX, view.revision)
    with pytest.raises(SourceError, match='Choose standalone'):
        sources.import_file('unsupported.xml', b'', view.revision)
    sources.select(SourceMode.STANDALONE, view.revision)
    assert sources.view().empty
    broker_original = sources.broker.read_bytes()
    candidate = backup(sources.user.with_name('upload.sqlite'), ('new.xml', flex(('DONOR', {}))))
    revision = sources.refresh(candidate.read_bytes(), sources.view().revision)
    assert sources.view().mode is SourceMode.STANDALONE
    sources.select(SourceMode.SONICTAX, revision)
    snapshot_original = sources.snapshot.read_bytes()
    restarted = BrokerSources(sources.snapshot, sources.broker, sources.user)
    snap_view = restarted.view()
    assert snap_view.mode is SourceMode.SONICTAX and snap_view.through == AS_OF
    with pytest.raises(SourceError, match='Choose standalone'):
        restarted.import_file('unsupported.xml', b'', snap_view.revision)
    sources.snapshot.rename(sources.snapshot.with_suffix('.saved'))
    assert restarted.view().mode is SourceMode.SONICTAX and restarted.view().error
    restarted.select(SourceMode.STANDALONE, snap_view.revision)
    assert restarted.view().empty and sources.broker.read_bytes() == broker_original
    assert sources.snapshot.with_suffix('.saved').read_bytes() == snapshot_original
    sources.broker.unlink()
    assert restarted.view().mode is SourceMode.STANDALONE and restarted.view().error


def test_import_overlap_duplicates_versions_and_file_rollback(sources):
    sources.select(SourceMode.STANDALONE, sources.view().revision)
    record = trade('shared-id', MONDAY, '10', '3')
    original = flex(('DONOR', {'Trades': [record], 'OpenPositions': True}), ('RECEIVER', {'Trades': [record]}))
    first, revision = sources.import_file('original.xml', original, sources.view().revision)
    assert first['canonical_created']['trade'] == 2
    duplicate, same_revision = sources.import_file('copy.xml', original, revision)
    assert duplicate['duplicate_file'] and same_revision == revision
    changed = flex(('DONOR', {'Trades': [record | {'tradePrice': '4'}]}), ('RECEIVER', {'Trades': [record]}))
    second, revision = sources.import_file('changed.xml', changed, revision)
    assert second['occurrences_added'] == 2 and second['source_versions_created'] == 1
    assert len(second['conflicts']) == 1
    transactions, statements = sources.view().history
    assert len(transactions) == 2 and len(statements) == 4
    assert [len(row.versions) for row in transactions] == [2, 1]
    with closing(sqlite3.connect(sources.broker)) as db, db:
        assert db.execute('SELECT xml FROM imported_files ORDER BY id').fetchall() == [(original,), (changed,)]
        db.execute('''CREATE TRIGGER reject_second_account BEFORE INSERT ON accounts
            WHEN NEW.broker_account_id='REJECT' BEGIN SELECT RAISE(ABORT, 'test failure'); END''')
    bad = flex(('FIRST', {'Trades': [record]}), ('REJECT', {'Trades': [record]}))
    # The writer accepts additive schema objects. Fail the second account after the first has been inserted.
    with pytest.raises(sqlite3.IntegrityError, match='test failure'):
        sources.import_file('atomic.xml', bad, revision)
    assert sources.view().history == (transactions, statements) and sources.view().revision == revision
    with closing(sqlite3.connect(sources.broker)) as db, db:
        db.execute('DROP TRIGGER reject_second_account')
    with pytest.raises(FlexParseError):
        sources.import_file('broken.xml', original[:-1], revision)
    outcome, revision = sources.import_file('atomic.xml', bad, revision)
    assert outcome['canonical_created']['trade'] == 2
    assert sources.import_file('atomic.xml', bad, revision)[0]['duplicate_file']


def test_refresh_waits_for_open_reader_and_preserves_snapshot_on_bad_upload(sources, monkeypatch):
    backup(sources.snapshot, ('old.xml', flex(('DONOR', {'end': FRIDAY}))))
    candidate = backup(sources.user.with_name('upload.sqlite'), ('new.xml', flex(('DONOR', {}))))
    original, new = sources.snapshot.read_bytes(), candidate.read_bytes()
    revision = sources.view().revision
    with pytest.raises((SnapshotError, sqlite3.DatabaseError)):
        sources.refresh(b'bad SQLite', revision)
    assert sources.snapshot.read_bytes() == original and sources.view().revision == revision
    from repository import sonictax_snapshot as adapter

    entered, release, staged = Event(), Event(), Event()
    connect = adapter._connect_read_only

    def keep_reader_open(path):
        connection = connect(path)
        if path == sources.snapshot:
            entered.set()
            if not release.wait(5):
                connection.close()
                pytest.fail('Reader was not released')
        elif path.name.startswith('.snapshot-'):
            staged.set()
        return connection

    monkeypatch.setattr(adapter, '_connect_read_only', keep_reader_open)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reader = pool.submit(sources.view)
        assert entered.wait(3)
        refresh = pool.submit(sources.refresh, new, revision)
        try:
            assert staged.wait(3) and not refresh.done()
            assert sources.snapshot.read_bytes() == original
        finally:
            release.set()
        assert reader.result().through == day(FRIDAY)
        assert refresh.result() != revision
    assert sources.snapshot.read_bytes() == new and sources.view().through == AS_OF


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows file sharing semantics')
def test_external_windows_lock_preserves_previous_snapshot_and_allows_retry(sources):
    backup(sources.snapshot, ('old.xml', flex(('DONOR', {'end': FRIDAY}))))
    new = backup(sources.user.with_name('upload.sqlite'), ('new.xml', flex(('DONOR', {})))).read_bytes()
    original = sources.snapshot.read_bytes()
    revision = sources.view().revision
    code = "import sys; f=open(sys.argv[1], 'rb'); print('locked', flush=True); sys.stdin.read(); f.close()"
    with subprocess.Popen([sys.executable, '-c', code, str(sources.snapshot)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as locker:
        try:
            assert locker.stdout.readline().strip() == 'locked'
            with pytest.raises(SnapshotError, match='Close other programs'):
                sources.refresh(new, revision)
            assert sources.snapshot.read_bytes() == original and sources.revision == revision
        finally:
            locker.stdin.close()
    assert sources.refresh(new, revision) != revision
    assert sources.snapshot.read_bytes() == new


def test_live_read_is_consistent_when_a_second_import_waits(sources, monkeypatch):
    sources.select(SourceMode.STANDALONE, sources.view().revision)
    first = flex(('DONOR', {'Trades': [trade('open', MONDAY, '10', '3')]}))
    second = flex(('DONOR', {'Trades': [trade('close', THURSDAY, '-10', '5')]}))
    _, revision = sources.import_file('first.xml', first, sources.view().revision)
    from repository import sonictax_snapshot as adapter

    entered, release, writer_started = Event(), Event(), Event()
    underlying = adapter._read_transactions

    def pause_after_transactions(db):
        rows = underlying(db)
        entered.set()
        assert release.wait(5)
        return rows

    monkeypatch.setattr(adapter, '_read_transactions', pause_after_transactions)

    def write():
        writer_started.set()
        return sources.import_file('second.xml', second, revision)

    with ThreadPoolExecutor(max_workers=2) as pool:
        reader = pool.submit(sources.view)
        assert entered.wait(3)
        writer = pool.submit(write)
        try:
            assert writer_started.wait(3) and not writer.done()
        finally:
            release.set()
        assert [tx.broker_id for tx in reader.result().history[0]] == ['open']
        assert writer.result()[1] != revision
    assert {tx.broker_id for tx in sources.view().history[0]} == {'open', 'close'}
    with pytest.raises(SourceError, match='source changed'):
        sources.change_ownership(Ownership(PAIR, day(MONDAY), AS_OF), revision)


def sample_files():
    out, incoming = _legs(when='08-Jan-26')
    opening = trade('stock-open', MONDAY, '10', '3')
    first = flex(('DONOR', {'Transfers': [out], 'Trades': [opening, option('short', MONDAY, '-2', '2', put_call='P')],
                            'CashTransactions': [cash('div', 'Dividends', '50', conid='100', actionID='div-a'),
                                                 cash('tax', 'Withholding Tax', '-5', conid='100', actionID='div-a')]}),
                 ('RECEIVER', {'Transfers': [incoming], 'end': FRIDAY}))
    second = flex(('RECEIVER', {'Trades': [trade('stock-close', FRIDAY, '-4', '5')], 'end': FRIDAY}),
                  ('DONOR', {'Trades': [opening, option('close', THURSDAY, '1', '1', put_call='P'),
                                        trade('conflict', FRIDAY, '1', '7', conid='900')],
                             'CorporateActions': [_stock_action('a', 'UNKNOWN', '999', '1')]}))
    third = flex(('RECEIVER', {'end': FRIDAY}),
                 ('DONOR', {'start': NEXT_MONDAY, 'Trades': [trade('conflict', FRIDAY, '1', '8', conid='900')]}))
    return ('first.xml', first), ('second.xml', second), ('third.xml', third)


class StableEvidence:
    """Compare analytical content while translating only database-local keys."""

    def __init__(self, history):
        self.accounts = {tx.account_id: (tx.broker, tx.account) for tx in history[0]}
        self.accounts.update({stmt.account_id: ('IBKR', stmt.broker_account) for stmt in history[1]})

    def normalize(self, value, field=''):
        if isinstance(value, BrokerTransaction):
            return broker_key(value), self.normalize(value.versions)
        if isinstance(value, SourceVersion):
            return version_key(value), self.normalize(value.occurrences)
        if isinstance(value, (Occurrence, StatementRef)):
            return reference_key(value)
        if isinstance(value, int) and field in {'account', 'account_id', 'zero_exposure_accounts'}:
            return self.accounts[value]
        if is_dataclass(value):
            return (type(value).__name__, tuple((entry.name, self.normalize(getattr(value, entry.name), entry.name))
                                               for entry in fields(value) if entry.compare))
        if isinstance(value, dict):
            if field in {'accounts', 'coverage', 'statements'}:
                return {self.accounts[key]: self.normalize(item) for key, item in value.items()}
            if field == 'groups':
                return {(self.accounts[account], *group): self.normalize(item)
                        for (account, *group), item in value.items()}
            return {key: self.normalize(item) for key, item in value.items()}
        if isinstance(value, (tuple, list, set, frozenset)):
            if field in {'keys', 'members', 'equity_members', 'option_members', 'distribution_members'}:
                return sorted((self.accounts[account], security) for account, security in value)
            return tuple(sorted((self.normalize(item, field) for item in value), key=repr))
        return value


def analytics(history, user, as_of=AS_OF):
    dash = load_dashboard(history=history, ownership_path=user, as_of=as_of)
    return {
        'activity': load_activity(history=history),
        'equities': load_realised_pnl(history=history, ownership_path=user, as_of=as_of),
        'options': load_options_pnl(history=history, as_of=as_of),
        'strategies': load_strategies(history=history, ownership_path=user, as_of=as_of),
        'income': load_income(history=history, as_of=as_of),
        'dashboard': dash.report(None, 'USD', DateRange(day(MONDAY), as_of)),
    }


def test_exact_analytics_and_ownership_parity_across_three_modes(sources):
    files = sample_files()
    backup(sources.snapshot, *files)
    save_ownership(Ownership(PAIR, day(MONDAY), AS_OF), sources.user)
    snapshot = sources.view()
    assert snapshot.mode is SourceMode.SONICTAX and snapshot.through == AS_OF
    sources.select(SourceMode.STANDALONE, snapshot.revision)
    revision = sources.view().revision
    for name, xml in reversed(files):
        _, revision = sources.import_file(name, xml, revision)
    standalone = sources.view()
    assert standalone.through == snapshot.through
    assert StableEvidence(snapshot.history).accounts != StableEvidence(standalone.history).accounts
    assert {broker_key(row): row.transaction_id for row in snapshot.history[0]} != {
        broker_key(row): row.transaction_id for row in standalone.history[0]}
    direct_path = backup(sources.user.with_name('live # SonicTax.sqlite'), files[1], files[2], files[0])
    original = direct_path.read_bytes()
    sources.select(SourceMode.SONICTAX_DIRECT, standalone.revision, direct_path)
    direct = sources.view()
    assert direct.through == snapshot.through and direct.mode is SourceMode.SONICTAX_DIRECT
    assert direct_path.read_bytes() == original
    left = analytics(snapshot.history, sources.user)
    baseline = StableEvidence(snapshot.history)
    baseline_holdings = _holding_parity(snapshot.history, sources.user, left)
    for view in (standalone, direct):
        actual = analytics(view.history, sources.user)
        evidence = StableEvidence(view.history)
        for section in left:
            assert baseline.normalize(left[section]) == evidence.normalize(actual[section]), (view.mode, section)
        assert baseline_holdings == _holding_parity(view.history, sources.user, actual), view.mode
    assert any(row.applied for row in left['equities'].movements if row.movement.kind == 'Transfer')
    assert left['dashboard'].totals.performance.combined.net != 0
    refs = left['activity'].rows
    assert {'Effective', 'Unresolved version'} <= {row.status for row in refs}
    # A competing version from the new source blocks the transfer while ownership remains saved.
    sources.select(SourceMode.STANDALONE, direct.revision)
    revision = sources.view().revision
    conflicting_out, _ = _legs(quantity='5', when='08-Jan-26')
    sources.import_file('conflict.xml', flex(('DONOR', {'Transfers': [conflicting_out]})), revision)
    movements = analytics(sources.view().history, sources.user)['equities'].movements
    assert not any(row.applied for row in movements if row.movement.kind == 'Transfer')
    assert PAIR in load_ownership(sources.user)


@pytest.mark.parametrize('schema_version', [4, 5])
def test_prepared_evidence_schemas_keep_existing_evidence_and_calculations(sources, schema_version):
    backup(sources.snapshot, *sample_files())
    save_ownership(Ownership(PAIR, day(MONDAY), AS_OF), sources.user)
    schema_3 = sources.view()
    transactions = read_transactions(sources.snapshot)
    expected = analytics(schema_3.history, sources.user)
    holdings = _holding_parity(schema_3.history, sources.user, expected)

    candidate = sources.user.with_name('candidate.sqlite')
    candidate.write_bytes(sources.snapshot.read_bytes())
    sources.select(SourceMode.SONICTAX_DIRECT, schema_3.revision, candidate)
    direct = sources.view()
    add_prepared_evidence(candidate, schema_version)
    original = candidate.read_bytes()
    assert sources.view() == direct
    sources.select(SourceMode.SONICTAX_DIRECT, direct.revision, candidate)

    revision = sources.refresh(original, direct.revision)
    sources.select(SourceMode.SONICTAX, revision)
    snapshot = sources.view()
    assert snapshot.history == direct.history == schema_3.history
    assert snapshot.through == schema_3.through
    assert read_transactions(sources.snapshot) == transactions
    results = analytics(snapshot.history, sources.user)
    assert results == expected
    assert _holding_parity(snapshot.history, sources.user, results) == holdings
    assert candidate.read_bytes() == sources.snapshot.read_bytes() == original


@pytest.mark.parametrize('schema_version', [4, 5])
def test_standalone_store_still_requires_its_own_schema(sources, schema_version):
    sources.select(SourceMode.STANDALONE, sources.view().revision)
    assert sources.view().empty
    add_prepared_evidence(sources.broker, schema_version)
    with pytest.raises(SnapshotError, match=f'standalone broker schema version {schema_version}'):
        read_history(sources.broker, standalone=True)


def _holding_parity(history, user, existing):
    holdings, realised = load_equity_workspace(history=history, ownership_path=user, as_of=AS_OF)
    options, _ = load_performance_replays(history=history, ownership_path=user, as_of=AS_OF)
    assert realised == existing['equities']
    assert options == existing['options']
    return StableEvidence(history).normalize(holdings.balances)


def test_verified_date_uses_continuous_coverage_not_latest_statement(sources):
    sources.select(SourceMode.STANDALONE, sources.view().revision)
    _, revision = sources.import_file('early.xml', flex(('A', {'end': FRIDAY}), ('B', {'end': THURSDAY})), sources.revision)
    sources.import_file('late.xml', flex(('A', {'start': '2026-02-01', 'end': '2026-02-15'})), revision)
    history = sources.view().history
    assert latest_verified_coverage(history, date(2026, 2, 16)) == day(FRIDAY)


def test_direct_path_migrates_old_settings_and_survives_switch_and_restart(sources):
    ownership = Ownership(PAIR, day(MONDAY), AS_OF)
    save_ownership(ownership, sources.user)
    with closing(sqlite3.connect(sources.user)) as db, db:
        db.execute("CREATE TABLE broker_source (id INTEGER PRIMARY KEY CHECK(id=1), "
                   "mode TEXT NOT NULL CHECK(mode IN ('standalone', 'sonictax')))")
        db.execute("INSERT INTO broker_source VALUES (1, 'sonictax')")
    backup(sources.snapshot, ('old.xml', flex(('DONOR', {'end': FRIDAY}))))
    direct_path = backup(sources.user.with_name('SonicTax live #1.sqlite'), ('live.xml', flex(('DONOR', {}))))
    original = direct_path.read_bytes()
    existing = sources.view()
    assert existing.mode is SourceMode.SONICTAX and existing.direct_path is None
    sources.select(SourceMode.SONICTAX_DIRECT, existing.revision, f'"{direct_path}"')
    assert load_source_settings(sources.user) == SourceSettings('sonictax-direct', direct_path.resolve())
    assert load_ownership(sources.user) == {PAIR: ownership}
    restarted = BrokerSources(sources.snapshot, sources.broker, sources.user)
    view = restarted.view()
    assert view.mode is SourceMode.SONICTAX_DIRECT and view.direct_path == direct_path and view.through == AS_OF
    with pytest.raises(SourceError, match='Choose standalone'):
        restarted.import_file('bad.xml', b'', view.revision)
    restarted.select(SourceMode.SONICTAX, view.revision)
    snapshot = restarted.view()
    assert snapshot.through == day(FRIDAY) and snapshot.direct_path == direct_path
    restarted.select(SourceMode.SONICTAX_DIRECT, snapshot.revision)
    assert restarted.view().through == AS_OF and direct_path.read_bytes() == original


@pytest.mark.parametrize('schema_version', [3, 4, 5])
def test_direct_activation_validates_path_schema_integrity_and_evidence(sources, schema_version):
    view = sources.view()
    with pytest.raises(SourceError, match='full path'):
        sources.select(SourceMode.SONICTAX_DIRECT, view.revision, 'relative.sqlite')
    missing = sources.user.with_name('missing.sqlite')
    with pytest.raises(SourceError, match='could not be found'):
        sources.select(SourceMode.SONICTAX_DIRECT, view.revision, missing)
    assert not missing.exists() and not sources.user.exists()
    candidate = backup(sources.user.with_name('candidate.sqlite'), ('live.xml', flex(('DONOR', {}))))
    with closing(sqlite3.connect(candidate)) as db, db:
        db.execute('PRAGMA user_version = 9')
    with pytest.raises(SnapshotError, match='schema version 9'):
        sources.select(SourceMode.SONICTAX_DIRECT, view.revision, candidate)
    with closing(sqlite3.connect(candidate)) as db, db:
        db.execute('PRAGMA user_version = 3')
        db.execute('CREATE TABLE invalid_link (account INTEGER REFERENCES accounts(id))')
        db.execute('INSERT INTO invalid_link VALUES (900)')
    if schema_version >= 4:
        add_prepared_evidence(candidate, schema_version)
    with pytest.raises(SnapshotError, match='invalid record relationships'):
        sources.select(SourceMode.SONICTAX_DIRECT, view.revision, candidate)
    assert not sources.user.exists() and sources.view().revision == view.revision
    with closing(sqlite3.connect(candidate)) as db, db:
        db.execute('DROP TABLE invalid_link')
    if schema_version >= 4:
        with closing(sqlite3.connect(candidate)) as db, db:
            db.execute('UPDATE flex_supporting_rows SET statement_index = 2')
        with pytest.raises(SnapshotError, match='invalid record relationships'):
            sources.select(SourceMode.SONICTAX_DIRECT, view.revision, candidate)
        with closing(sqlite3.connect(candidate)) as db, db:
            db.execute('UPDATE flex_supporting_rows SET statement_index = 1')
    with closing(sqlite3.connect(candidate)) as db, db:
        db.execute('DROP TRIGGER immutable_files_update')
        db.execute("UPDATE imported_files SET sha256 = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'")
    with pytest.raises(SnapshotError, match='does not match its SHA-256'):
        sources.select(SourceMode.SONICTAX_DIRECT, view.revision, candidate)
    assert sources.view().mode is None


def test_moved_and_incompatible_direct_source_keep_mode_and_recover(sources):
    backup(sources.snapshot, ('backup.xml', flex(('DONOR', {}))))
    direct_path = backup(sources.user.with_name('original.sqlite'), ('live.xml', flex(('DONOR', {'end': FRIDAY}))))
    sources.select(SourceMode.SONICTAX_DIRECT, sources.view().revision, direct_path)
    available = sources.view()
    moved = direct_path.rename(direct_path.with_name('moved.sqlite'))
    unavailable = sources.view()
    assert unavailable.mode is SourceMode.SONICTAX_DIRECT and unavailable.direct_path == direct_path
    assert not unavailable.history[1] and 'new full path' in unavailable.error
    assert unavailable.revision != available.revision
    sources.select(SourceMode.SONICTAX_DIRECT, unavailable.revision, moved)
    recovered = sources.view()
    assert recovered.through == day(FRIDAY) and recovered.direct_path == moved
    with closing(sqlite3.connect(moved)) as db, db:
        db.execute('PRAGMA user_version = 6')
    incompatible = sources.view()
    assert incompatible.mode is SourceMode.SONICTAX_DIRECT and 'schema version 6' in incompatible.error
    assert incompatible.revision != recovered.revision and sources.view().revision == incompatible.revision
    with pytest.raises(ValueError, match='separate database'):
        sources.select(SourceMode.SONICTAX_DIRECT, incompatible.revision, sources.snapshot)
    sources.select(SourceMode.SONICTAX, incompatible.revision)
    assert sources.view().mode is SourceMode.SONICTAX and sources.view().direct_path == moved


def _append_prepared_import(writer, prepared):
    writer.execute('ATTACH DATABASE ? AS imported', (str(prepared),))
    writer.execute('BEGIN IMMEDIATE')
    for table in ('accounts', 'imported_files', 'broker_transactions', 'source_versions', 'statement_occurrences'):
        writer.execute(f'INSERT INTO main.{table} SELECT * FROM imported.{table} AS new '
                       f'WHERE new.id NOT IN (SELECT id FROM main.{table})')
    writer.execute('INSERT INTO main.broker_trades SELECT * FROM imported.broker_trades '
                   'WHERE transaction_id NOT IN (SELECT transaction_id FROM main.broker_trades)')


@pytest.mark.parametrize('journal', ['wal', 'delete'])
def test_direct_reload_observes_only_committed_imports(sources, journal, monkeypatch):
    initial = ('first.xml', flex(('DONOR', {'end': FRIDAY, 'Trades': [trade('open', MONDAY, '10', '3')]})))
    extra = ('next.xml', flex(('DONOR', {'Trades': [trade('close', THURSDAY, '-10', '5')]})))
    path = backup(sources.user.with_name('live.sqlite'), initial)
    updated = backup(sources.user.with_name('pending.sqlite'), initial, extra)
    sources.select(SourceMode.SONICTAX_DIRECT, sources.view().revision, path)
    before = sources.view()
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute(f'PRAGMA journal_mode = {journal}').fetchone()[0] == journal
        _append_prepared_import(writer, updated)
        if journal == 'wal':
            from repository import sonictax_snapshot as adapter

            snapshotted, release = Event(), Event()
            actual = adapter._read_transactions

            def pause_after_transactions(db):
                result = actual(db)
                snapshotted.set()
                assert release.wait(5)
                return result

            monkeypatch.setattr(adapter, '_read_transactions', pause_after_transactions)
            with ThreadPoolExecutor(max_workers=1) as pool:
                reader = pool.submit(sources.view)
                try:
                    assert snapshotted.wait(3)
                    writer.commit()
                    assert path.with_name(path.name + '-wal').stat().st_size > 0
                finally:
                    release.set()
                during = reader.result()
        else:
            during = sources.view()
            writer.commit()
        assert during.history == before.history and during.revision == before.revision
        with pytest.raises(SourceError, match='source changed'):
            sources.change_ownership(Ownership(PAIR, day(MONDAY), AS_OF), before.revision)
        assert not load_ownership(sources.user)
        after = sources.view()
        assert not after.error and after.revision != before.revision
        assert {tx.broker_id for tx in after.history[0]} == {'open', 'close'} and after.through == AS_OF
        assert sources.view().revision == after.revision


def test_direct_exclusive_lock_is_reported_as_retryable(sources):
    path = backup(sources.user.with_name('live.sqlite'), ('original.xml', flex(('DONOR', {}))))
    sources.select(SourceMode.SONICTAX_DIRECT, sources.view().revision, path)
    previous = sources.view()
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('BEGIN EXCLUSIVE')
        busy = sources.view()
        assert busy.mode is SourceMode.SONICTAX_DIRECT and 'busy' in busy.error and 'retry' in busy.error
        assert busy.revision == previous.revision and not busy.history[1]
        writer.rollback()
    assert sources.view() == previous
