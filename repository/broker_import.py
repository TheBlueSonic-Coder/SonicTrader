"""SonicTrade-owned schema and atomic IBKR Flex ingestion."""

import hashlib
import json
import sqlite3
from collections import defaultdict
from contextlib import closing, contextmanager
from pathlib import Path

from repository.flex_parser import parse_bytes
from repository.sonictax_snapshot import (
    BROKER_APPLICATION_ID, BROKER_SCHEMA_VERSION, SNAPSHOT_PATH, USER_DATABASE_PATH, _read_history,
)
from repository.user_store import protect_path


MIGRATIONS = ('001_initial.sql', '002_integrity.sql')


def _apply(connection, filename):
    sql = (Path(__file__).parent / 'migrations' / filename).read_text(encoding='utf-8')
    statement = ''
    for line in sql.splitlines(True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ''
    if statement.strip():
        raise ValueError('Incomplete migration SQL: ' + filename)


def _objects(connection):
    return {(kind, name): ' '.join(sql.split()) for kind, name, sql in
            connection.execute('SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL')}


def _expected():
    reference = sqlite3.connect(':memory:')
    try:
        for filename in MIGRATIONS:
            _apply(reference, filename)
        return _objects(reference)
    finally:
        reference.close()


def _validate(connection):
    actual = _objects(connection)
    for key, definition in _expected().items():
        if actual.get(key) != definition:
            raise ValueError('Missing or changed schema object: {}'.format(key[1]))


def _validate_records(connection):
    invalid = connection.execute(
        "SELECT id FROM broker_transactions WHERE "
        "(kind IN ('trade','cash') AND leg_key<>'') OR "
        "(kind='corporate_action' AND length(trim(leg_key))=0)"
    ).fetchone()
    if invalid:
        raise ValueError('Existing transaction has an invalid leg identity')
    for table, kind in (('broker_trades', 'trade'), ('cash_transactions', 'cash'),
                        ('corporate_actions', 'corporate_action')):
        if connection.execute(
            'SELECT s.transaction_id FROM ' + table + ' s JOIN broker_transactions t '
            'ON t.id=s.transaction_id WHERE t.kind<>?', (kind,)
        ).fetchone():
            raise ValueError('Existing transaction has an incorrect subtype')


@contextmanager
def _transaction(connection):
    if connection.in_transaction:
        raise ValueError('Nested imports are not supported')
    connection.execute('BEGIN IMMEDIATE')
    try:
        yield
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(name + ' must be a nonempty string without surrounding whitespace')
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(name + ' must not contain control characters')
    return value


def _store_records(connection, xml, original_name, broker, account, records):
    """Store a batch for one account, even if these XML bytes already exist.

    Multiple accounts/batches can ingest the same file. Locators must identify
    records globally within that file, including account context. No whole-file
    completion is inferred. `duplicate` means bytes already stored, not records
    skipped; `occurrences_added` reports new records in this batch. On reimport,
    return all unresolved conflicts associated with the file, across accounts.
    """
    if not connection.in_transaction:
        raise ValueError('Record storage requires an active transaction')
    if not isinstance(xml, bytes):
        raise TypeError('XML must be bytes')
    broker = _text(broker, 'broker')
    account = _text(account, 'account')
    digest = hashlib.sha256(xml).hexdigest()
    added = 0
    existing = connection.execute(
        'SELECT id,xml FROM imported_files WHERE sha256=?', (digest,)
    ).fetchone()
    if existing:
        file_id = existing[0]
        if existing[1] != xml:
            raise ValueError('Stored hash does not match XML bytes')
    else:
        file_id = connection.execute(
            'INSERT INTO imported_files(sha256,xml,original_name) VALUES(?,?,?)',
            (digest, xml, str(original_name))
        ).lastrowid
    found = connection.execute(
        'SELECT id FROM accounts WHERE broker=? AND broker_account_id=?',
        (broker, account)
    ).fetchone()
    account_id = found[0] if found else connection.execute(
        'INSERT INTO accounts(broker,broker_account_id) VALUES(?,?)', (broker, account)
    ).lastrowid
    for record in records:
        kind = record['kind']
        if kind not in ('trade', 'cash', 'corporate_action'):
            raise ValueError('Unknown transaction kind')
        namespace = _text(record['namespace'], 'namespace')
        broker_id = _text(record['broker_id'], 'broker_id')
        locator = _text(record['locator'], 'locator')
        leg = record.get('leg_key', '')
        action_id = ''
        if kind == 'corporate_action':
            leg = _text(leg, 'leg_key')
            action_id = _text(record['action_id'], 'action_id')
        elif leg != '':
            raise ValueError('Trades and cash transactions must have an empty leg_key')
        attributes = record['attributes']
        if not isinstance(attributes, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in attributes.items()
        ):
            raise TypeError('Original attributes must be strings; floats are forbidden')
        payload = json.dumps(attributes, sort_keys=True, ensure_ascii=True,
                             separators=(',', ':'))
        identity = (account_id, kind, namespace, broker_id, leg)
        found = connection.execute(
            'SELECT id FROM broker_transactions WHERE account_id=? AND kind=? '
            'AND identity_namespace=? AND broker_id=? AND leg_key=?', identity
        ).fetchone()
        if found:
            tid = found[0]
        else:
            tid = connection.execute(
                'INSERT INTO broker_transactions'
                '(account_id,kind,identity_namespace,broker_id,leg_key) VALUES(?,?,?,?,?)',
                identity
            ).lastrowid
            if kind == 'corporate_action':
                # First-seen canonical grouping remains unchanged. Each source
                # version below independently preserves its incoming grouping.
                connection.execute('INSERT INTO corporate_actions VALUES(?,?)',
                                   (tid, action_id))
            else:
                table = {'trade': 'broker_trades', 'cash': 'cash_transactions'}[kind]
                connection.execute('INSERT INTO ' + table + ' VALUES(?)', (tid,))
        version = connection.execute(
            'SELECT id FROM source_versions WHERE transaction_id=? '
            'AND attributes_json=? AND action_id=?', (tid, payload, action_id)
        ).fetchone()
        vid = version[0] if version else connection.execute(
            'INSERT INTO source_versions(transaction_id,attributes_json,action_id) '
            'VALUES(?,?,?)', (tid, payload, action_id)
        ).lastrowid
        occurrence = connection.execute(
            'SELECT transaction_id,version_id FROM statement_occurrences '
            'WHERE file_id=? AND source_locator=?', (file_id, locator)
        ).fetchone()
        if occurrence:
            if occurrence != (tid, vid):
                raise sqlite3.IntegrityError('Source locator already identifies different data')
        else:
            connection.execute(
                'INSERT INTO statement_occurrences'
                '(file_id,source_locator,transaction_id,version_id) VALUES(?,?,?,?)',
                (file_id, locator, tid, vid)
            )
            added += 1
    conflicts = []
    rows = connection.execute(
        'SELECT DISTINCT o.transaction_id,o.version_id FROM statement_occurrences o '
        'WHERE o.file_id=? AND (SELECT count(*) FROM source_versions v '
        'WHERE v.transaction_id=o.transaction_id)>1 ORDER BY o.transaction_id,o.version_id',
        (file_id,)
    ).fetchall()
    for tid, vid in rows:
        others = connection.execute(
            'SELECT id FROM source_versions WHERE transaction_id=? AND id<>? ORDER BY id',
            (tid, vid)
        ).fetchall()
        conflicts.append({'transaction_id': tid, 'version_id': vid,
                          'existing_version_ids': [row[0] for row in others]})
    return {'file_id': file_id, 'duplicate': bool(existing),
            'occurrences_added': added, 'conflicts': conflicts}


class FlexImportError(ValueError):
    """The parsed document cannot be imported completely and consistently."""


def _mapped(record):
    attributes = dict(record.attributes)
    identifier = _text(attributes.get('transactionID'), 'transactionID')
    # Identity uses the supplied broker transaction identifier, never prices,
    # dates, position quantities, execution IDs or a file-relative row number.
    result = dict(kind=record.kind, namespace='transactionID', broker_id=identifier,
                  locator=record.locator, attributes=attributes)
    if record.kind == 'cash':
        # Original dateTime was required by the parser. Require its separate
        # reporting date too, so adjustments cannot lose either date unnoticed.
        _text(attributes.get('reportDate'), 'cash reportDate')
    if record.kind == 'corporate_action':
        result['leg_key'] = identifier
        result['action_id'] = _text(attributes.get('actionID'), 'actionID')
    return result


def _population(connection):
    result = dict(trade=0, cash=0, corporate_action=0)
    result.update(connection.execute('SELECT kind,count(*) FROM broker_transactions GROUP BY kind'))
    return result


def _import_parsed_flex(connection, parsed, original_name):
    """Atomically import every supported transaction in the parsed file.

    The entire XML file, including all contained account statements, shares one
    transaction. Orders and known ancillary rows are explicitly excluded and
    counted. No partial ParsedFlex object or subset of records is accepted.
    Completeness is verified on every call, including identical-file reimports.
    """
    xml = parsed.original_xml
    batches = []
    record_count = 0
    excluded_orders = 0
    for statement in parsed.statements:
        account = _text(statement.attributes['accountId'], 'accountId')
        batch = []
        for record in statement.records:
            if record.kind == 'order':
                excluded_orders += 1
                continue
            mapped = _mapped(record)
            batch.append(mapped)
            record_count += 1
        batches.append((account, batch))
    if connection.execute('PRAGMA foreign_keys').fetchone() != (1,):
        raise FlexImportError('Use a connection with foreign keys enabled')
    if connection.execute('PRAGMA recursive_triggers').fetchone() != (1,):
        raise FlexImportError('Use a connection with recursive triggers enabled')
    with _transaction(connection):
        before = _population(connection)
        versions_before = connection.execute('SELECT count(*) FROM source_versions').fetchone()[0]
        for account, records in batches:
            for record in records:
                if record['kind'] == 'corporate_action':
                    old = connection.execute(
                        "SELECT t.leg_key FROM broker_transactions t JOIN accounts a "
                        "ON a.id=t.account_id WHERE a.broker='IBKR' AND a.broker_account_id=? "
                        "AND t.kind='corporate_action' AND t.identity_namespace='transactionID' "
                        'AND t.broker_id=?', (account, record['broker_id'])
                    ).fetchall()
                    if any(row[0] != record['leg_key'] for row in old):
                        raise FlexImportError('Existing corporate-action identity uses a different leg key')
        results = [_store_records(connection, xml, original_name, 'IBKR', account, records)
                   for account, records in batches]
        file_id = results[0]['file_id']
        after = _population(connection)
        created = {kind: after[kind] - before[kind] for kind in after}
        added = sum(result['occurrences_added'] for result in results)
        result = dict(
            file_id=file_id, duplicate_file=results[0]['duplicate'],
            complete=True, statement_count=len(parsed.statements),
            parsed_counts=parsed.counts, counts_by_account=parsed.counts_by_account,
            canonical_created=created, unique_transaction_counts=after,
            canonical_reuses=record_count - sum(created.values()),
            occurrences_added=added, occurrences_already_present=record_count - added,
            source_versions_created=connection.execute('SELECT count(*) FROM source_versions')
            .fetchone()[0] - versions_before,
            conflicts=results[-1]['conflicts'], excluded_order_records=excluded_orders,
            excluded_ancillary_records=sum(r.tag != 'Transfer' for s in parsed.statements for r in s.ancillary_records))
        transfer_count = sum(r.tag == 'Transfer' for s in parsed.statements for r in s.ancillary_records)
        # Verify the new file through the shared evidence reader before commit.
        statements = _read_history(connection, file_id=None if transfer_count else file_id)[1]
        transfers = [row for statement in statements for row in statement.transfers]
        imported_transfers = [row for row in transfers if row.source.file_id == file_id]
        if len(imported_transfers) != transfer_count:
            raise FlexImportError('Transfer occurrences differ from the complete document')
        result['transfer_records'] = transfer_count
        if imported_transfers:
            versions = defaultdict(set)
            for row in transfers:
                attrs = row.attributes
                versions[attrs['accountId'], attrs['transactionID']].add(tuple(sorted(attrs.items())))
            identities = {(row.attributes['accountId'], row.attributes['transactionID']) for row in imported_transfers}
            result['transfer_conflicts'] = sum(len(versions[key]) > 1 for key in identities)
    return result


def _open_broker_writer(path: Path) -> sqlite3.Connection:
    protect_path(path, SNAPSHOT_PATH, USER_DATABASE_PATH, path.parent / 'application.sqlite')
    path = path.resolve()
    connection = sqlite3.connect(f"{path.as_uri()}?mode=rwc", uri=True, isolation_level=None)
    try:
        connection.execute("PRAGMA recursive_triggers = ON")
        with _transaction(connection):
            app_id = connection.execute("PRAGMA application_id").fetchone()[0]
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if app_id == 0 and version == 0 and not _objects(connection):
                for filename in MIGRATIONS:
                    _apply(connection, filename)
                connection.execute(f"PRAGMA application_id = {BROKER_APPLICATION_ID}")
                connection.execute(f"PRAGMA user_version = {BROKER_SCHEMA_VERSION}")
            elif app_id != BROKER_APPLICATION_ID or version != BROKER_SCHEMA_VERSION:
                raise FlexImportError("The file is not a supported SonicTrade standalone broker database.")
            _validate(connection)
            _validate_records(connection)
            if connection.execute("PRAGMA foreign_key_check").fetchone():
                raise FlexImportError("The standalone broker database has invalid evidence relationships.")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection
    except BaseException:
        connection.close()
        raise


def import_flex_bytes(path: Path, xml: bytes, original_name: str) -> dict:
    """Import one complete statement file using the designated standalone store."""
    parsed = parse_bytes(xml)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(_open_broker_writer(path)) as connection:
        return _import_parsed_flex(connection, parsed, original_name)


def initialize_empty_broker(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _open_broker_writer(path).close()
