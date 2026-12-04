# Broker data sources

Choose a source during setup or open **Settings → Broker data source**. The available choices are a direct SonicTax connection, a SonicTax snapshot, and standalone Flex import. Both SonicTax modes accept schemas 3, 4, and 5. An installation with an existing valid snapshot starts in snapshot mode when there is no saved source choice. The header shows the active source and the latest verified continuous coverage date across accounts. Individual accounts can have earlier cutoffs or gaps. Open the Dashboard’s calculation coverage details to inspect them.

## Connect directly to SonicTax

1. Select **Connect to SonicTax database**. Use **Browse** or paste the full path to SonicTax’s existing SQLite database on this computer.
2. Select **Continue** in setup or **Save source** in Settings. SonicTrade checks schema compatibility, SQLite integrity, and original broker evidence before saving the absolute path in its local settings database.
3. After importing statements in SonicTax, select **Reload broker data** in the SonicTrade header. Each load reads one committed database state. A subsequent reload includes new commits and refreshes open analytics views when the evidence changes.

The connection uses SQLite `mode=ro` with a regular read transaction and the database’s own journal mode. If an import temporarily holds an exclusive lock, wait for it to finish and reload. If the database moves or its schema becomes incompatible, open **Settings → Broker data source** and browse to the new location or choose a compatible source explicitly. SonicTrade retains the saved choice while its database is unavailable.

## Refresh a SonicTax snapshot

1. Update broker history in SonicTax and prepare a complete standalone SQLite backup with all committed changes included.
2. Choose **Use SonicTax snapshot** in SonicTrade Settings and select the backup with **Upload snapshot**. If switching modes, select **Save source** after the upload succeeds.
3. SonicTrade verifies the SQLite database and original Flex evidence before replacing its local copy at `data/sonictax.sqlite`. If another program locks the file, close it and retry the upload. SonicTrade keeps the installed copy when replacement fails.

Use a SQLite backup rather than copying a live database out of a folder with an open journal or WAL. Once installed, the SonicTax copy is read-only. Select another source explicitly if you want to use it while the current source is unavailable.

## Import Flex XML in standalone mode

Choose **Standalone mode**, then open **Import Flex** and select one or more Activity Flex XML files. Each file is atomic, including files with several accounts. An exact duplicate keeps the existing evidence. Overlapping documents add distinct source occurrences. Changes to an existing broker transaction add competing versions and are visible in Activity. Check each upload result before relying on the history.

### Activity Flex query for either source

Use an IBKR **Activity Flex Query** and export XML with account IDs, statement periods, detail levels, transaction and action IDs, and original currencies and amounts. The supported envelope is `FlexQueryResponse` with type `AF` and a counted `FlexStatements` container. Export the following sections for each account.

| Section | Detail needed |
| --- | --- |
| Trades | Executions, including book trades. Include trade and report dates, time, transaction and related IDs, instrument and underlying identifiers, option terms, position action ID, open/close and event flags, quantity, price, proceeds, net cash, commissions, and taxes. |
| Cash Transactions | Detail rows with transaction ID, action and security links, cash type, signed amount, currency, event and report dates, and settlement date where supplied. |
| Corporate Actions | Detail rows with transaction and action IDs, security identifiers, type, dates, descriptions, signed quantity, and original cash and value fields. |
| Account Information | Account ID, opening date, and base currency. |
| Transfers | Transfer detail with account and counterparty IDs, transaction and instruction IDs, security identifiers, date, type, direction, and signed quantity. Include explicit empty sections for periods with no transfers so SonicTrade can verify continuity. |
| Statement of Funds | Dated posting types, account and transaction links, currencies, amounts, and descriptions for cash corroboration. |
| Conversion Rates | Dated source and destination currencies and rates where available. |

Trades, Cash Transactions, and Corporate Actions must be present even when empty. The importer retains supported ancillary evidence and original XML. Orders and Open Positions in a supported export are preserved in the original XML. SonicTrade builds positions from the evidence used by its calculations. The [SonicTax technical reference](sonictax_reference.md) lists the precise XML names and field mappings.

## Local storage and read boundaries

- `data/sonictax.sqlite` holds the independently prepared SonicTax snapshot copy. The adapter uses immutable SQLite reads for all supported SonicTax schemas. Application reads and replacement share a guard so Windows readers close before the atomic install.
- `data/broker.sqlite` holds standalone broker evidence. The importer owns evidence writes and migrations. Analytics take a consistent read-only SQLite transaction and use the same evidence projection as SonicTax mode.
- `data/sonictrade.sqlite` holds the active mode, the last selected direct connection path, and ownership confirmations. On each replay, an ownership confirmation applies to its broker account pair and covered date when the active evidence supports the transfer. Source revisions prevent obsolete calculations and actions from carrying across a change.

The Flex parser, canonical import and integrity checks, and broker-schema migrations were ported from the local SonicTax working tree with HEAD `f2f55c00826e56e83f494a1ee713068f9b403ddc`. SonicTrade’s standalone broker store uses schema 3 with its own SQLite application ID. Keep original broker records, investor databases, and SQLite sidecars local.

## Optional read-only IBKR API connection

Open **Settings → IBKR API connection** to view current broker balances and positions or test market data. For the paper IB Gateway, enable socket clients and **Read-Only API**. SonicTrade defaults to `127.0.0.1:4002`. Historical calculations continue to use the selected broker data source.

Enter an unexpired equity option conId and choose the requested feed mode. SonicTrade subscribes to the option and its underlying for 15 seconds and displays the feed mode IBKR delivered and each quote field’s receipt time.

**Milestone 12 closed on 4 December 2026.** The read-only paper connection delivered live bids and asks for both instruments during regular U.S. trading hours. Both subscriptions were cancelled when the test finished.
