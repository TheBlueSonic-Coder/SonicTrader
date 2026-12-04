# Risk workspace

Risk is part of SonicTrade's normal application and broker-source lifecycle. It groups current-risk questions in one navigation entry and keeps research explicitly historical. Dashboard, Options, Equities, Strategies, Income, Insights, Activity and Settings retain their established pages and calculations.

| Area | Contents | Evidence |
| --- | --- | --- |
| Overview | Headline metrics, concise historical lessons and links to detailed research | The existing written-put research for the active source, currency and statement cutoff |
| Expiry exposure | Open written-put gross strike cash by expiry, with underlying drilldown and coverage | Replayed Activity Flex evidence at the selected statement cutoff |
| Pre-trade review | A manually entered or IBKR-qualified option, an optional quoted premium, and the dated historical exposure review for supported short puts | Imported statement evidence, a separately timestamped market quote and a separate, scoped broker account observation |
| Research | Options tail audit, drawdown episodes, size and severity, assignment follow-through, and trading behaviour | Completed or qualified dated orders and assignment lineages. Withheld outcomes and partial coverage stay visible |

Risk uses the shared page header, theme, source switching, panels and tables. The common currency and statement cutoff apply throughout the workspace. Relevant research views expose the option cohort and behavioural comparison controls. The behaviour boundary is editable and initially uses the midpoint of the verified source date range, independent of outcomes.

Overview is the default Risk view. It uses the written-put cohort and the midpoint between the earliest statement start and selected cutoff for both behaviour comparisons. The headline metrics and historical lessons use the same report values as Research. Typical win means the median winning order. Each supporting research link opens the corresponding cohort or comparison and dates. The detailed views retain their own controls for further investigation. Sparse or incomplete evidence appears with the relevant sample limits.

## Evidence boundaries

Risk reads account closure dates from retained Activity Flex statements. When IBKR supplies no closure date, **Settings → Account lifecycle** lets the investor confirm a date. Confirmations are saved in the local settings database against the broker account ID. Risk applies a valid closure after the closure day to holdings, short-put exposure, expiry concentration and pre-trade comparisons. Historical research requires coverage through the applicable part of the account's lifetime. The replay retains actual statement dates, executions, and both sides of internal transfers, including the original lot cost and acquisition date.

A proposal is unsaved. Select a qualified stock option inside Risk or use **Review in Risk** from Compare Strikes. The exact market contract supplies identity, currency, strike, expiry and option type. A manual short put remains available offline. The premium is an explicit manual assumption or a usable bid or ask chosen by the investor. Strike cash for a standard short put uses 100 shares per contract. A selected call shows an option-only break-even at expiry, with the underlying and quote visible separately. See [Live market intelligence](live-market-intelligence.md) for market freshness and handoff details. The dated scenario reports complete exposure only when supported. A positive partial observation remains a labelled verified subtotal. Unknown exposure and empty incomplete scopes remain unavailable. Gross strike cash excludes premium, offsets, portfolio margin, other commitments and positions outside the supported scope.

Pre-trade existing shares, including verified assignment-origin shares, come from the existing equity analysis and FIFO. Broker symbol aliases are conveniences for choosing an exact underlying identity. Ambiguous or unknown symbols suppress identity-dependent results, and exact share quantities remain separate from native-currency cash.

Risk uses a dated IBKR Open Positions summary for the exact account and contract when one is available, with the holdings replay as the other source of dated share counts. Agreeing duplicate records are counted once. If the portfolio is incomplete, Risk labels the verified subtotal or shows separate counts when the surviving contract IDs differ. The assignment scenario adds the proposed share delivery to the existing net share count and shows the percentage increase when that starting count is positive. Broker share quantities are separate from replay lots, assignment origin, cost basis and P&L. Holdings and assignment scenarios use imported statements even when Gateway is disconnected. The connected account observation is separate from both the imported holdings and the market quote. Known IBKR paper account identifiers are ineligible for the shares and cash panel.

The live observation uses the application’s existing IBKR session after both its position and account-summary synchronization complete. Multiple managed accounts require explicit selection. The observer gives a timestamped signed stock quantity for a matching exact stock contract and distinct scoped broker cash and margin tags. An absent or unverified stock row is withheld. Disconnect, incomplete synchronization and upstream loss withhold current observations. Risk does not start a connection, request extra subscriptions or send orders.

The existing position payload does not reliably identify each option's exact underlying and standard equity deliverable. Cash tags and position messages also update independently. The production candidate therefore withholds current gross option obligations and uncommitted cash and does not combine a current cash field with dated obligations. Future work would require scoped contract and deliverable validation and synchronized current position and settled-cash evidence, with account and currency alignment. Broker AvailableFunds and ExcessLiquidity retain their own meaning. [IBKR positions](https://www.interactivebrokers.com/docs/tws-api/doc/accounts/positions) · [IBKR account summary](https://www.interactivebrokers.com/docs/tws-api/doc/accounts/summary)

Research calculations never use live observations. They preserve their final-close and entry evidence definitions, use dated outcome and coverage restrictions, and make availability visible. No Risk page creates an investor rule, changes a strategy decision or interprets a historical association as a recommendation.

Assignment follow-through combines allocated put cash, realised stock results and verified call results. Ordinary dividend and distribution cash postings appear in Income and are excluded from assignment follow-through because they have no verified allocation to individual assignment lineages. The combined figure represents trading P&L, and shares still held have no completed stock outcome.

## Integration boundary

The integration branch descends from the validated main baseline. The original experiment started on an independent root with equivalent application code. The integration selectively ports its calculation kernels and synthetic regression cases, adds a source-scoped workspace, and renders the results inside the existing app. The standalone lab runner, fixture generator, copied database mode, sample cash, private study reports, screenshots and agent files are outside the production change.

A Risk workspace is scoped to one loaded historical source revision. Bounded caches reuse option, holdings and historical projections within that source and selected date. Calculations run outside the NiceGUI event loop. The existing source reload lifecycle replaces the workspace on revision changes, and a superseded request cannot render a proposal or historical report.


## Verification and performance

The full suite passed **301 tests**, including the ported analytics cases, the read-only observer cases and a normal workspace projection test. An independent reviewer matched **135 fields** against the original lab calculations across three currencies, three cutoffs, reports and proposals. They also exercised the standard app with a fictional observer, independently verified account and currency isolation, and checked that a stale status withholds live values without altering the dated scenario. The fixture databases passed integrity and foreign-key checks and retained their hashes.

Five alternating warmed Chrome rounds compared identical fictional normal-app sources at the validated baseline and integration candidate.

| Page | Baseline median | Integration median |
| --- | ---: | ---: |
| Dashboard | 382 ms | 383 ms |
| Options history | 418 ms | 376 ms |
| Insights | 544 ms | 605 ms |
| Settings | 295 ms | 297 ms |

The median paired changes were +43 ms, +6 ms, +17 ms and +32 ms respectively, and the observed paired ranges crossed zero. These local timings do not establish a general regression or speedup. Engine fixture outputs for the established pages matched exactly.

In a separate synthetic scale check of **876 canonical records across 12 accounts**, five samples per path measured new-workspace median calculation times of **204 ms** for expiry exposure, **1.00 s** for overlap research and **384 ms** for a pre-trade proposal. Re-evaluating a warmed same-date proposal took **9 ms** at the median. These measurements exclude initial database loading and browser rendering.


The final standard-app browser walkthrough covered all seven Risk views, light and dark themes, Settings navigation, date and currency changes, validation, and the disconnected observer at desktop and phone widths. The independent reviewer changed from standalone to a fictional SonicTax snapshot while a proposal was in flight, verified that the old proposal cleared, then switched back and recovered the original source’s exposure. No actual broker endpoint was used for verification. Fictional captures and browser logs are kept outside tracked production files.

Five warm Chrome runs on the fictional preview measured a median of 376 ms (344–499 ms observed) from Dashboard to visible Risk expiry figures and chart, and 128 ms (109–199 ms observed) from an entered GBP proposal’s Review click to its figures and chart. Input entry and browser startup were outside those timings.
