CREATE TABLE replacement_source_versions (
    id INTEGER PRIMARY KEY,
    transaction_id INTEGER NOT NULL REFERENCES broker_transactions(id),
    attributes_json TEXT NOT NULL,
    action_id TEXT NOT NULL DEFAULT '',
    UNIQUE(transaction_id, attributes_json, action_id),
    UNIQUE(id, transaction_id)
);
INSERT INTO replacement_source_versions(id, transaction_id, attributes_json, action_id)
SELECT v.id, v.transaction_id, v.attributes_json, COALESCE(a.broker_action_id, '')
FROM source_versions v LEFT JOIN corporate_actions a ON a.transaction_id=v.transaction_id;
DROP TABLE source_versions;
ALTER TABLE replacement_source_versions RENAME TO source_versions;
CREATE TRIGGER immutable_source_versions_update BEFORE UPDATE ON source_versions
BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;
CREATE TRIGGER immutable_source_versions_delete BEFORE DELETE ON source_versions
BEGIN SELECT RAISE(ABORT, 'broker source is immutable'); END;
CREATE TRIGGER immutable_files_insert BEFORE INSERT ON imported_files
WHEN EXISTS (SELECT 1 FROM imported_files WHERE id=NEW.id OR sha256=NEW.sha256)
BEGIN SELECT RAISE(ABORT, 'imported files cannot be replaced'); END;
CREATE TRIGGER validate_transaction_insert BEFORE INSERT ON broker_transactions
WHEN (NEW.kind IN ('trade','cash') AND NEW.leg_key <> '')
  OR (NEW.kind='corporate_action' AND length(trim(NEW.leg_key))=0)
  OR length(trim(NEW.identity_namespace))=0 OR length(trim(NEW.broker_id))=0
BEGIN SELECT RAISE(ABORT, 'invalid broker transaction identity'); END;
CREATE TRIGGER validate_account_insert BEFORE INSERT ON accounts
WHEN length(trim(NEW.broker))=0 OR length(trim(NEW.broker_account_id))=0
BEGIN SELECT RAISE(ABORT, 'empty account identity'); END;
CREATE TRIGGER validate_occurrence_insert BEFORE INSERT ON statement_occurrences
WHEN length(trim(NEW.source_locator))=0
BEGIN SELECT RAISE(ABORT, 'empty source locator'); END;
CREATE TRIGGER validate_trade_insert BEFORE INSERT ON broker_trades
WHEN NOT EXISTS(SELECT 1 FROM broker_transactions WHERE id=NEW.transaction_id AND kind='trade')
BEGIN SELECT RAISE(ABORT, 'incorrect trade subtype'); END;
CREATE TRIGGER validate_cash_insert BEFORE INSERT ON cash_transactions
WHEN NOT EXISTS(SELECT 1 FROM broker_transactions WHERE id=NEW.transaction_id AND kind='cash')
BEGIN SELECT RAISE(ABORT, 'incorrect cash subtype'); END;
CREATE TRIGGER validate_action_insert BEFORE INSERT ON corporate_actions
WHEN NOT EXISTS(SELECT 1 FROM broker_transactions WHERE id=NEW.transaction_id AND kind='corporate_action')
  OR length(trim(NEW.broker_action_id))=0
BEGIN SELECT RAISE(ABORT, 'incorrect corporate action subtype'); END;
CREATE TRIGGER validate_version_insert BEFORE INSERT ON source_versions
WHEN NOT EXISTS(SELECT 1 FROM broker_transactions WHERE id=NEW.transaction_id
    AND ((kind='corporate_action' AND length(trim(NEW.action_id))>0)
      OR (kind<>'corporate_action' AND NEW.action_id='')))
BEGIN SELECT RAISE(ABORT, 'incorrect version action grouping'); END;
