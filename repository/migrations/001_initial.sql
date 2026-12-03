CREATE TABLE accounts (
    id INTEGER PRIMARY KEY,
    broker TEXT NOT NULL,
    broker_account_id TEXT NOT NULL,
    UNIQUE (broker, broker_account_id)
);
CREATE TABLE imported_files (
    id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL UNIQUE CHECK(length(sha256) = 64),
    xml BLOB NOT NULL CHECK(typeof(xml) = 'blob'),
    original_name TEXT NOT NULL
);
CREATE TABLE broker_transactions (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    kind TEXT NOT NULL CHECK(kind IN ('trade', 'cash', 'corporate_action')),
    identity_namespace TEXT NOT NULL,
    broker_id TEXT NOT NULL,
    leg_key TEXT NOT NULL,
    UNIQUE(account_id, kind, identity_namespace, broker_id, leg_key)
);
CREATE TABLE source_versions (
    id INTEGER PRIMARY KEY,
    transaction_id INTEGER NOT NULL REFERENCES broker_transactions(id),
    attributes_json TEXT NOT NULL,
    UNIQUE(transaction_id, attributes_json),
    UNIQUE(id, transaction_id)
);
CREATE TABLE statement_occurrences (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES imported_files(id),
    source_locator TEXT NOT NULL,
    transaction_id INTEGER NOT NULL REFERENCES broker_transactions(id),
    version_id INTEGER NOT NULL,
    FOREIGN KEY(version_id, transaction_id) REFERENCES source_versions(id, transaction_id),
    UNIQUE(file_id, source_locator)
);
CREATE TABLE broker_trades (
    transaction_id INTEGER PRIMARY KEY REFERENCES broker_transactions(id)
);
CREATE TABLE cash_transactions (
    transaction_id INTEGER PRIMARY KEY REFERENCES broker_transactions(id)
);
CREATE TABLE corporate_actions (
    transaction_id INTEGER PRIMARY KEY REFERENCES broker_transactions(id),
    broker_action_id TEXT NOT NULL
);
CREATE TRIGGER immutable_files_update BEFORE UPDATE ON imported_files
BEGIN SELECT RAISE(ABORT, 'imported files are immutable'); END;
CREATE TRIGGER immutable_files_delete BEFORE DELETE ON imported_files
BEGIN SELECT RAISE(ABORT, 'imported files are immutable'); END;

CREATE TRIGGER immutable_accounts_update BEFORE UPDATE ON accounts BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;
CREATE TRIGGER immutable_accounts_delete BEFORE DELETE ON accounts BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;

CREATE TRIGGER immutable_broker_transactions_update BEFORE UPDATE ON broker_transactions BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;
CREATE TRIGGER immutable_broker_transactions_delete BEFORE DELETE ON broker_transactions BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;

CREATE TRIGGER immutable_source_versions_update BEFORE UPDATE ON source_versions BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;
CREATE TRIGGER immutable_source_versions_delete BEFORE DELETE ON source_versions BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;

CREATE TRIGGER immutable_statement_occurrences_update BEFORE UPDATE ON statement_occurrences BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;
CREATE TRIGGER immutable_statement_occurrences_delete BEFORE DELETE ON statement_occurrences BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;

CREATE TRIGGER immutable_broker_trades_update BEFORE UPDATE ON broker_trades BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;
CREATE TRIGGER immutable_broker_trades_delete BEFORE DELETE ON broker_trades BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;

CREATE TRIGGER immutable_cash_transactions_update BEFORE UPDATE ON cash_transactions BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;
CREATE TRIGGER immutable_cash_transactions_delete BEFORE DELETE ON cash_transactions BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;

CREATE TRIGGER immutable_corporate_actions_update BEFORE UPDATE ON corporate_actions BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;
CREATE TRIGGER immutable_corporate_actions_delete BEFORE DELETE ON corporate_actions BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;
