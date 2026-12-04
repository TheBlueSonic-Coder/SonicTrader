"""SonicTrade's local settings and decision database boundary."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
import sqlite3

from repository.sonictax_snapshot import BROKER_DATABASE_PATH, DATA_DIRECTORY, SNAPSHOT_PATH


USER_APPLICATION_ID = 0x534F4E54


@dataclass(frozen=True)
class SourceSettings:
    mode: str
    direct_path: Path | None = None


@dataclass(frozen=True)
class BrokerEndpoint:
    host: str = '127.0.0.1'
    port: int = 4002
    client_id: int = 12

    def __post_init__(self):
        if not self.host or any(c.isspace() for c in self.host) or '://' in self.host:
            raise ValueError('Enter a host name or IP address.')
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError('Port must be a whole number from 1 to 65535.')
        if type(self.client_id) is not int or not 1 <= self.client_id <= 2147483647:
            raise ValueError('Use a positive, unique client ID. ID 0 binds manual orders.')


def load_broker_endpoint(path: Path) -> BrokerEndpoint:
    if path.exists():
        with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True)) as db:
            validate_user_store(db)
            if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='ibkr_endpoint'").fetchone():
                row = db.execute('SELECT host, port, client_id FROM ibkr_endpoint WHERE id=1').fetchone()
                if row:
                    return BrokerEndpoint(*row)
    return BrokerEndpoint()


def save_broker_endpoint(path: Path, endpoint: BrokerEndpoint):
    with write_user_store(path) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS ibkr_endpoint
                      (id INTEGER PRIMARY KEY CHECK(id=1), host TEXT NOT NULL,
                       port INTEGER NOT NULL, client_id INTEGER NOT NULL)''')
        db.execute('''INSERT INTO ibkr_endpoint VALUES(1,?,?,?)
                      ON CONFLICT(id) DO UPDATE SET host=excluded.host, port=excluded.port,
                      client_id=excluded.client_id''', (endpoint.host, endpoint.port, endpoint.client_id))


def same_file(left: Path, right: Path) -> bool:
    return left.resolve() == right.resolve() or (left.exists() and right.exists() and left.samefile(right))


def protect_path(path: Path, *protected: Path) -> None:
    if any(same_file(path, other) for other in (*protected, DATA_DIRECTORY / 'application.sqlite')):
        raise ValueError('Broker evidence and SonicTrade settings require separate database files.')


def validate_user_store(db: sqlite3.Connection) -> None:
    if db.execute('PRAGMA application_id').fetchone()[0] != USER_APPLICATION_ID:
        raise ValueError('The selected file is not a SonicTrade settings database.')


@contextmanager
def write_user_store(path: Path):
    protect_path(path, SNAPSHOT_PATH, BROKER_DATABASE_PATH, path.parent / 'application.sqlite')
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(f'{path.as_uri()}?mode=rwc', uri=True)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if (db.execute('PRAGMA application_id').fetchone()[0] == 0
                and not db.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone()):
            db.execute(f'PRAGMA application_id = {USER_APPLICATION_ID}')
        validate_user_store(db)
        yield db


def _source_columns(db: sqlite3.Connection) -> set[str]:
    return {name for name, in db.execute("SELECT name FROM pragma_table_info('broker_source')")}


def load_source_settings(path: Path) -> SourceSettings | None:
    if not path.exists():
        return None
    with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        validate_user_store(db)
        columns = _source_columns(db)
        if not columns:
            return None
        direct_path = 'direct_path' if 'direct_path' in columns else 'NULL'
        row = db.execute(f'SELECT mode, {direct_path} FROM broker_source WHERE id=1').fetchone()
        if row is None or row[0] not in ('sonictax', 'standalone', 'sonictax-direct'):
            raise ValueError('The saved broker data source setting is invalid.')
        return SourceSettings(row[0], Path(row[1]) if row[1] else None)


def load_account_closures(path: Path) -> dict[str, date]:
    if not path.exists():
        return {}
    with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True)) as db:
        validate_user_store(db)
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='account_closures'").fetchone():
            return {}
        return {account: date.fromisoformat(closed)
                for account, closed in db.execute('SELECT broker_account, closed_on FROM account_closures')}


def save_account_closure(path: Path, account: str, closed: date | None) -> None:
    with write_user_store(path) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS account_closures (
            broker_account TEXT PRIMARY KEY NOT NULL, closed_on TEXT NOT NULL
        )''')
        if closed is None:
            db.execute('DELETE FROM account_closures WHERE broker_account=?', (account,))
        else:
            db.execute('''INSERT INTO account_closures VALUES (?, ?)
                          ON CONFLICT(broker_account) DO UPDATE SET closed_on=excluded.closed_on''',
                       (account, closed.isoformat()))


def save_source_settings(path: Path, settings: SourceSettings) -> None:
    if settings.direct_path is not None and not settings.direct_path.is_absolute():
        raise ValueError('The direct SonicTax database path must be absolute.')
    with write_user_store(path) as db:
        columns = _source_columns(db)
        legacy = bool(columns and 'direct_path' not in columns)
        if legacy:
            db.execute('ALTER TABLE broker_source RENAME TO broker_source_legacy')
        db.execute('''
            CREATE TABLE IF NOT EXISTS broker_source (
                id INTEGER PRIMARY KEY CHECK (id=1),
                mode TEXT NOT NULL CHECK (mode IN ('sonictax', 'standalone', 'sonictax-direct')),
                direct_path TEXT,
                CHECK (mode <> 'sonictax-direct' OR (direct_path IS NOT NULL AND length(direct_path) > 0))
            )
        ''')
        # The complete new setting replaces the singleton row in this transaction.
        db.execute('''
            INSERT INTO broker_source (id, mode, direct_path) VALUES (1, ?, ?)
            ON CONFLICT (id) DO UPDATE SET mode=excluded.mode, direct_path=excluded.direct_path
        ''', (settings.mode, str(settings.direct_path) if settings.direct_path is not None else None))
        if legacy:
            db.execute('DROP TABLE broker_source_legacy')
