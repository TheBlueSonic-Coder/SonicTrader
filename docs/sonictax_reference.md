# SonicTax technical reference for SonicTrade

Broker evidence reviewed 26 November 2026, with schema 5 compatibility reviewed 3 December 2026 against the SonicTax development checkout. Source paths below are relative to SonicTax's `work/sqlite-foundation/` unless prefixed with “SonicTax root”. The read-only broker evidence adapter is the runtime integration boundary for both SonicTax connection modes. Broker observations refer to the reviewed IBKR Activity Flex exports and source checks. Acceptance rules inferred from those observations apply to the supported profile.

## SQLite schema and source identity

SonicTrade accepts SonicTax snapshots and direct databases with `PRAGMA user_version` of 3, 4, or 5. Migrations `001_initial.sql`, `002_integrity.sql` and `003_option_share_bridge.sql` in `cgt_db/migrations/` define the source store and bridge tables. Migration `004_flex_evidence.sql` adds three tables and leaves the broker evidence columns and relationships used by SonicTrade intact. Migration `005_flex_statement_reference.sql` adds a unique index on `flex_statements(file_id, statement_index)` to speed up foreign-key checks and preserves the logical evidence schema.

| Table | Keys and relationship |
|---|---|
| `accounts` | `id` is the local key. `(broker, broker_account_id)` is unique. One account has many canonical transactions. |
| `imported_files` | `id`, unique `sha256`, original XML BLOB `xml`, `original_name`. Each file supplies zero or more occurrences and can contain multiple statements. |
| `broker_transactions` | `id`, `account_id → accounts.id`, `kind`, `identity_namespace`, `broker_id`, `leg_key`. The five non-ID fields together form the canonical unique key. Kinds are `trade`, `cash` and `corporate_action`. |
| `source_versions` | `id`, `transaction_id → broker_transactions.id`, `attributes_json`, `action_id`. The triple `(transaction_id, attributes_json, action_id)` is unique. A canonical transaction can have multiple immutable versions. |
| `statement_occurrences` | `id`, `file_id → imported_files.id`, `source_locator`, `transaction_id`, `version_id`. Unique on `(file_id, source_locator)`. The composite foreign key `(version_id, transaction_id)` proves which transaction owns the observed version. |
| `broker_trades`, `cash_transactions`, `corporate_actions` | One-to-one subtype tables keyed by `transaction_id`. Only `corporate_actions` has a further field, `broker_action_id`. Source amounts and instrument fields live in the version JSON. |
| `option_share_bridges` | Reviewed option-event and share-execution links. Each endpoint is a transaction/version pair. Unique per option-version/share-version pair. Stores linked share quantity, target, status and reason. |
| `option_premium_allocations` | References a bridge and an opening premium transaction/version. Unique per bridge and premium version. Stores source currency, original and allocated amounts, rate/date/source, GBP adjustment and allocation method as text. |
| `user_tax_classifications`, `investment_decisions`, `share_confirmations`, `option_confirmations`, `income_reviews` | SonicTax decisions. The first is keyed by canonical transaction. Investment decisions are effective-dated by security and can supersede another decision. Share and option confirmations are singleton payloads. Income reviews are keyed by year. The last four tables are additive application tables, independent of the core schema version. |

Source rows are append-only under the database integrity triggers. Source references use both transaction and version IDs. For references that must survive reimport or a rebuilt database, retain the canonical broker key and file hash plus XML locator alongside the snapshot-local IDs. Across the supported schemas, SonicTrade reads broker evidence from `accounts`, `broker_transactions`, `source_versions`, `statement_occurrences`, and `imported_files`. It verifies the original XML against its hash and stored occurrences when loading history, and projects statement coverage, transfers and funds postings from that XML. For schemas 4 and 5, direct activation checks each distinct supporting-row reference to its statement once and uses SQLite's foreign-key check for the other tables.

### Schema 4 supporting evidence for future use

| Added table | Deferred opportunity |
|---|---|
| `flex_statements` | Use prepared statement and section headers to check account coverage and query scope while reducing repeated XML parsing. |
| `flex_supporting_rows` | Use source-linked transfers and funds rows for existing reconciliation, and evaluate order links, open-position snapshots and exact-date conversion rates as cross-checks. Orders, positions and funds mirrors must stay separate from canonical postings. |
| `flex_evidence_proofs` | Evaluate the per-file digest and its checks against the retained XML and occurrences before using prepared rows as an additional evidence source. |

SonicTrade continues to use the original XML for its evidence projection across the supported schemas. For SonicTax's prepared projection and proof checks, see `cgt_db/flex_evidence.py`.

### Flex XML mapping

The supported root is an unnamespaced `FlexQueryResponse type="AF"` with a counted `FlexStatements` container. Each statement has `accountId`, `fromDate` and `toDate`. `Trades`, `CashTransactions` and `CorporateActions` must be present, even when empty. The parser preserves exact file bytes, individual field strings, blank optional fields and unknown attributes on accepted records. It validates supported tags and levels, account consistency, declared counts and required numeric syntax.

| Flex record | Identity and important fields |
|---|---|
| `Trades/Trade`, `EXECUTION` | Namespace `transactionID`, broker ID from `transactionID`, empty leg key. Preserve `tradeID`, `ibExecID`, `ibOrderID`, original/related IDs and `positionActionID` as evidence. Record `conid`, `symbol`, `assetCategory`, `tradeDate`, `dateTime`, `reportDate`, signed `quantity`, `buySell`, `tradePrice`, `currency`, `proceeds`, `netCash`, `ibCommission`, `ibCommissionCurrency`, `taxes` and `fxRateToBase`. Option terms add `underlyingConid`, `putCall`, `strike`, `expiry`, `multiplier`, `openCloseIndicator`, `transactionType` and `notes`. Observed book trades can have blank `ibExecID`. |
| Order-level `Trade` or `Order` | Parser recognises `ORDER` and requires `ibOrderID` or `orderID`. The importer excludes order rows from canonical executions. |
| `CashTransactions/CashTransaction`, `DETAIL` | Namespace and broker ID from `transactionID`, empty leg key. Preserve `type`, signed `amount`, `currency`, `dateTime`, `reportDate`, optional `settleDate`, and link evidence such as `actionID`, `conid` and `tradeID`. The importer requires the separate `reportDate`. |
| `CorporateActions/CorporateAction`, `DETAIL` | `transactionID` supplies both broker ID and leg key. `actionID` groups distinct legs and is preserved on the version. Keep `type`, `description`, `actionDescription`, `conid`, dates, signed `quantity`, `currency`, `amount`, `proceeds` and `value`. Multiple legs can share an action ID. |
| `Transfers/Transfer`, `TRANSFER` | Ancillary identity is broker, statement account and `transactionID`. Keep `date`, `type`, `direction`, `assetCategory`, signed `quantity`, security IDs, counterparty `account` and position-instruction IDs where present. |
| `AccountInformation`, `StmtFunds/StatementOfFundsLine`, `ConversionRates/ConversionRate` | Ancillary evidence for account lifecycle/base currency, cash posting corroboration, and dated currency pairs. Keep apart from transaction counts. |

Reference: `ibkr_flex/parser.py`, `ibkr_flex/importer.py`, `PARSER_README.md`, `MILESTONE_REVIEW.md`. The parser README describes an earlier profile. Use current parser code for added ancillary sections.

### Duplicate detection, versions and corrections

1. Deduplicate exact XML bytes by SHA-256. For each source locator, verify that reimport resolves to the same transaction and version. Overlapping statements retain separate occurrences even when their records resolve to one version.
2. Reuse the canonical ID for the full account-scoped key. Reuse a version for identical canonical JSON and action grouping. A changed price or action grouping on the same identity appends a competing version. A reused file locator with changed content fails atomically. The importer verifies the complete expected occurrence population, including on reimport.
3. SonicTax's strict selector uses the sole version or requires an explicit candidate with the complete acknowledged version set and reason. An obsolete selection fails when the candidate set changes. Ordinary application preparation can pick the lowest version ID for payloads differing only in `rtn` execution metadata. Reviewed requests keep their own selections.
4. Distinct broker IDs remain distinct postings. Retain original/related IDs and signed reversing or replacement rows. Link them where specific evidence supports it. The reviewed implementation provides no general cancel/rebook supersession rule. For example, withholding refunds and replacement charges remain separate signed records within the action group.

SonicTax's calculation-side integrity check rehashes and reparses original XML, then compares every expected imported row with its stored locator, identity and version. SonicTrade's [Milestone 1 adapter](../repository/sonictax_snapshot.py) checks schema and stored relationships. XML-level completeness is a separate check. SonicTrade's activity projection applies the `rtn` equivalence rule to trades with the same action grouping, and shows material conflicts as unresolved candidates.

Reference: `cgt_db/repository.py`, `cgt_matching/database.py` (`_verify_files`, `_select_versions`), `cgt_matching/application_request.py` (`effective_share_confirmations`).

## Options

### Event identification and quantity reconciliation

The normaliser works on selected `OPT` trade versions. It keys the supported contract by account, option conid, underlying conid, put/call, strike, expiry, multiplier and currency. It retains exact signed source quantities and normalises the quantity consumed by the event to a positive Decimal. A buy must have positive source quantity and a sell negative source quantity.

| Evidence in the supported profile | Event and position |
|---|---|
| `ExchTrade`, `O`, ordinary notes (blank, `P`, `SL`) | Buy opens purchased inventory. Sell opens written inventory. |
| `ExchTrade`, `C`, ordinary notes | Sell closes purchased inventory. Buy closes written inventory. |
| `BookTrade`, `C`, `Ep` | Expiry closes the signed position implied by side. Cash absence alone is insufficient to identify expiry. |
| `BookTrade`, `C`, `A` | Assignment closes written inventory. A share link is a separate evidence requirement. |
| `BookTrade`, `C`, `Ex` | Exercise closes purchased inventory. Share delivery and supported exercise type are checked separately. |

Replay orders events by trade date, derived time key, then numeric transaction/version IDs for deterministic ties. Purchased and written balances are independent. Add openings and subtract closures, expiries, assignments and exercises. Partial closes leave a remainder and later periods can consume earlier openings. A close exceeding prior available quantity produces a source-linked discrepancy and prevents subsequent closes from yielding a reliable balance on that position. Use the exception alongside any returned balance. Unsupported flags, sign mismatches and conflicting terms produce exceptions. Duplicate source references are rejected before replay.

Reference: `cgt_matching/option_events.py`, `cgt_matching/option_replay.py`, `STANDALONE_OPTIONS_STAGE1.md`. The root `OPTIONS_ENGINE_HANDOVER.md` is a superseded gap assessment.

### Option-to-share links

Automatic preparation supports written call/put assignments and purchased-call exercises. It requires a unique underlying stock execution with the same account, exact `positionActionID`, matching underlying conid, trade date and currency, and strike equal to share execution price. The expected delivery is the option quantity times the multiplier, with share purchases for written puts and purchased calls, and share sales for written calls. The automatic path requires multiplier 100 and explicit zero option-event cash and commission. A book-entry share leg must carry the corresponding event marker. Ambiguous, reserved or missing legs remain unresolved.

Explicit bridges can cover multiple fills by validating total delivery and each share fill. Premium allocation must reference the applicable opening versions and cannot exceed available source cash or be consumed twice. Stale versions and pending or exception decisions do not qualify. Unsupported automatic cases include nonstandard multipliers, mixed purchased exercises with standalone closes/expiries, or insufficient premium/FX evidence.

The link and quantity conservation are reusable. SonicTax's GBP allocation, acquisition-cost/proceeds adjustment target and position valuation rules belong to its tax calculation. Choose SonicTrade's performance treatment independently.

Reference: `cgt_matching/application_bridges.py`, `cgt_matching/database.py` (`_option_share_bridges`), `cgt_db/option_share_bridge.py`, `OPTION_SHARE_BRIDGE_README.md`.

### Adjustments and identity continuity

- **Explicit source-bound exception.** Bind all selected versions, original terms, event types, sides and quantities. A missing or changed source invalidates the review. Some historical cases reconcile through a reviewed quantity transformation, while others carry a one-to-one quantity through revised terms. Keep both original and normalised quantities.
- **Source-backed split.** The automatic path uses one dated option split action, an unambiguous ratio, zero cash fields, exact position delta and inverse strike change, stable remaining terms, and a finite exact decimal when translating post-split quantities into original units. Same-day execution ambiguity prevents derivation.
- **Strike-only or underlying-ID transition.** Under one account and option conid, accept one strictly dated transition with a positive carry, one position type and a fully offset, nonnegative ledger. Strike-only accepts openings and ordinary closures. The underlying-ID path also accepts expiry. Reject conflicting populated underlying security IDs, evidence of nonstandard deliverables, a separate option action, simultaneous strike and underlying changes, or assignment/exercise in these automatic paths. Explicit decisions take precedence. Shared conid and ticker similarity alone are insufficient.

Reference: `cgt_matching/application_identities.py`, `cgt_matching/option_events.py`, `STANDALONE_OPTIONS_STAGE5B.md`, SonicTax root `docs/OPTION_STRIKE_CONTINUITY.md`. The latter reports 124 targeted tests for the underlying-ID follow-up and separate read-only replay comparisons.

## Corporate actions, transfers and coverage

- **Splits and reverse splits.** Parse one unambiguous positive ratio from `FS`/`RS` descriptions, then verify signed quantities against the previous account/conid holding. Supported shapes are a same-conid positive delta or a removal and delivery pair. Reconstruct quantity from explicit openings, intervening executions, prior recognised action deltas and reconciled dated custody movements. Guards include same-day activity or transfers, an occupied replacement conid and unsupported combined actions. A bounded single-account paired delivery can use the recorded rounded quantity when the exact entitlement is within half the source quantity's last decimal unit. Carry forward both leg references. Reference: `cgt_matching/application_actions.py`, `cgt_matching/corporate_actions.py`, SonicTax root `docs/AUTOMATIC_TRANSFER_SPLITS.md`.
- **Mergers and other actions.** Correlate selected surrender and receipt legs by account/action/date and test the documented ratio against delivered shares exactly. Look for cash on the legs, linked cash transactions and corroborating funds lines. Exact action/security evidence or a direct related transaction ID can link cash. Ticker/date proximity and the broker `value` field cannot establish cash consideration. Cash legs remain signed and separate, and missing cash-query scope or final settlement evidence leaves finality unresolved even with exact shares. Spin-offs and unsupported mixed distributions need additional delivery/valuation evidence before posting. For a rights lapse the current verified path checks issuer terms, quantity, signed cash, conflicting related records and continuous coverage across the lifecycle. A fully reconciled unpaid lapse is recorded without a trade or cash posting. Mixed subscriptions with actual deliveries still need review. Reference: `cgt_matching/merger_reconciliation.py`, `cgt_matching/rights_treatment.py`, SonicTax root `docs/MERGER_REVIEW.md` and the evidence and regression sections of `docs/NICEGUI_CA_UI_5.md`.
- **Custody transfers.** Reparse `Transfers` and hash canonical attributes per broker/account/transaction identity. Preserve all occurrences and flag conflicting versions. An internal candidate requires one unique reciprocal `OUT`/`IN` pair across accounts, same security/date, exactly offset signed quantity, reciprocal counterparty accounts and compatible supplied IDs. A mechanical pair is evidence of the movement. Common beneficial ownership is a separate fact. Inbound free-of-payment securities can establish arrival date and quantity. Earlier acquisition cost requires separate evidence. Cash-only zero-quantity transfer rows stay outside security reconciliation. Avoid recognising an arrival as a new trade or counting earlier history twice. Reference: `cgt_db/security_transfers.py`, `cgt_matching/transfer_history.py`, SonicTax root `docs/TRANSFERS_2.md` through `docs/TRANSFERS_4.md`.
- **Opening positions and coverage.** Merge inclusive statement periods per account and check exact leading, interior and trailing gaps against the requested window. Statement dates come from the original XML, independently of activity dates. Verified `AccountInformation.dateOpened/dateClosed` can bound inactivity if selected broker records do not contradict it. Missing or conflicting lifecycle fields cannot prove inactivity. SonicTax accepts a bounded weekend-only interior gap bracketed by observed statements if no selected source contradicts it. Weekday or unbracketed gaps remain open. An evidenced absence of opening positions, a reviewed opening, imported predecessor trades and transferred inventory are distinct inputs. Missing opening quantity or cost remains unresolved despite continuous later statements. SonicTax's reviewed openings, pool costs, look-ahead windows and weekend convention are application choices to evaluate independently. Reference: `cgt_matching/database.py` (`_verify_files`, `_reviewed_period_coverage`), `application_request.py` in the same package, SonicTax root `docs/FIRST_ACCOUNT_YEAR_COVERAGE_REGRESSION.md` and `docs/HISTORY_DEFAULTS_WEEKEND_COVERAGE.md`.

## Cash, fees and currencies

- **Cash ledger.** Preserve signed Decimal amounts and separate event, report and settlement dates. The read-only ledger retains distributions, payment in lieu, withholding, interest, funding, fees and other precise broker types. A withholding link uses exact account, non-empty action ID, conid and currency. Multiple distribution legs stay grouped, and delayed adjustments can link to earlier cash without changing dates or allocating across legs. Require matching signed `DEP`/`WITH` funds evidence when classifying funding automatically. Ancillary funds lines corroborate canonical cash rows and must never be posted as additional cash.
- **Trade commissions.** Keep signed `ibCommission` and its own currency distinct from price, proceeds and taxes. The supported option replay consumes `netCash` as commission-inclusive, derives pre-fee cash as `netCash - ibCommission` for audit, and rejects differing option cash and commission currencies. Avoid charging the embedded commission twice. A daily commission rebate can have representations across Cash Transactions, Statement of Funds and overlapping exports. Same-account identity, amount and referenced trading date must agree. SonicTax's equal allocation across eligible market executions, with an exact final residual, is an estimate. The broker evidence does not establish trade-level rebate attribution.
- **FX.** Preserve the rate direction and original currency for each component. Exact-date broker reference rates come from `ConversionRate.fromCurrency`, `toCurrency`, `reportDate` and `rate`. The implemented GBP path expects GBP per source unit and treats contradictory rates for the same needed pair/date as an exception. The application cash path can use a source-specific `fxRateToBase` with verified GBP account base and exact signed funds corroboration. It does not borrow a neighbouring day's rate. Sterling reporting and monthly FX are SonicTax choices. SonicTrade should decide reporting currency and valuation-date policy separately.



Reference: `cgt_db/cash_ledger.py`, `cgt_matching/preparation.py` (`reference_rates`, `commission_rebates`), `cgt_matching/option_replay.py` (`_cash_inputs`), `APPLICATION_CASH_SIMPLIFICATION.md`, SonicTax root `docs/COMMISSION_REBATES.md`.

## Regression cases and independent reuse

Use new or verified synthetic fixture builders. The raw broker XML fixtures and private replay stores contain investor evidence and should stay in SonicTax's local validation environment. Where a module mixes synthetic tests with historical reviewed decisions, extract the generic fixture shape and expected evidence result only. Short test filenames in the table are relative to `tests/`.

| Reusable component | Existing regression fixtures and expected outcomes |
|---|---|
| Flex parsing, canonical identity, deduplication and integrity | `tests/test_parser.py`, `test_database.py`, `test_regressions.py`. Explicit empty sections pass, missing sections fail, blank book-trade execution ID is valid, same broker ID in two accounts is independent, and overlapping inputs add occurrences. A competing price/action version survives reimport, while changed content under a reused locator rolls back. |
| Option event normalisation and quantity replay | `tests/test_option_events.py`, `test_option_replay.py`. Partial cross-period close leaves the expected remainder, long and short inventory stay independent, excess closure yields a discrepancy, and expiry/assignment/exercise retain source references. Reuse the event and quantity logic separately from the annual valuation wrapper. |
| Contract identity and source-bound review | `tests/test_option_strike_continuity.py`, `test_application_source_preparation.py`, `test_option_events.py`. An exact split and an offset strike-only or underlying-only transition preserve original terms. Changed source versions, quantity, deliverables or ambiguous dates stay unresolved. Recreate reviewed historical examples with synthetic IDs and quantities. |
| Delivery linking and one-time consumption | `tests/test_option_share_bridge.py`, `test_application_options.py`. Full multi-fill delivery reconciles under explicit review. The application can derive a missing bridge when the broker evidence meets its strict criteria. Wrong underlying, pending approval or excess allocation blocks recognition. Verify conservation of premium and quantities independently of the downstream treatment. |
| Action, transfer and coverage reconciliation | `tests/test_automatic_transfer_splits.py`, `test_merger_reconciliation.py`, `test_security_transfers.py`, `test_weekend_statement_coverage.py`, `test_application_history_qualifications.py`. Paired transfer supplies quantity to a later split. An ambiguous or absent counterpart stays open. Exact merger delivery still requires settlement evidence. A bracketed weekend can pass the SonicTax convention. A missing acquisition, missing option premium or weekday gap still requires evidence. |
| Cash, fees and rate evidence | `tests/test_cash_ledger.py`, `test_commission_rebates.py`, `test_application_cash_evidence.py`, `test_option_replay.py`. Delayed signed corrections keep their original dates. Conflicting rebate mirrors block allocation. Duplicate representations count once. A missing exact option rate fails without a neighbouring-date fallback. |

The strongest independent reuse candidates are the strict Flex parser, canonical identity and occurrence checks, pure quantity replay, bounded delivery and corporate-action matching, signed cash grouping, and the interval-gap algorithm. Port the algorithm or fixtures behind SonicTrade's own adapter and types. Cost pooling, premium recognition, tax-period replay, and review defaults remain specific to SonicTax. The reviewed sources cover a bounded Flex profile. Additional templates, generalized cancel/rebook semantics, nonstandard option deliverables, ambiguous corporate actions and missing outside-broker opening history require separate evidence before expanding support.

### Validation reviewed

- The import milestone reports 98 passing tests across database, parser and importer, with overlapping exports, late-reported cash and preserved corporate-action legs checked against broker files. Synthetic cases supply the changed-version and multi-account checks. See `MILESTONE_REVIEW.md`.
- The transfer/split follow-up reports 103 passing targeted tests per checked source copy, including exact and rounded deliveries, intervening executions and rejection of ambiguous custody evidence. See SonicTax root `docs/AUTOMATIC_TRANSFER_SPLITS.md`.
- The handover reran 246 focused SonicTax tests across three passing selections using disposable fixtures and the SonicTrade Python environment. The selections covered parsing, schema regressions, option replay and continuity, bridges, action and transfer reconciliation, cash and fees, and statement coverage. The snapshot schema check read metadata only.
S
