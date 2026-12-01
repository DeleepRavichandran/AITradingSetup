# Financial Intelligence & Evidence upgrade: delivery (phase 1)

- **Starting commit:** `e5a4d80`. Commits in this phase: `50b0754`, `a12150f`, `d90931e` and this report.
- **Gap analysis before the work:** `docs/FIN_INTEL_GAP_ANALYSIS.md`.
- **Unchanged:** live order routing stays off (`LIVE_TRADING_ENABLED=false`); the trading methodology, rules and the
  historical paper account are untouched; nothing was merged into main.

## What was built

### P0: market data integrity (the 30 Nov Angel One incident)

| | |
|---|---|
| Underlying cause | **Not determinable from stored data**: only parsed rows were kept, so the raw Angel answer for 15:21 is gone. What is established: the poller stores `getCandleData` output unchanged, and the bad rows had prices ~3% away plus a volume that only rose (millions per "minute"). Raw answers are now kept, so the next occurrence can be traced to the provider. |
| Raw provider answers | Every answer and every refused request is stored verbatim (`raw_payloads`, `raw_candles`): request window, arrival time, SHA-256, the provider's own timestamp text, and the normalized time. `ScreeningStore.raw_for(symbol, ts)` links any candle to the answers that carried it. |
| Out-of-session candles | Quarantined with a reason. They used to be dropped silently. |
| Suspicious candles | `bar_suspect` (e5a4d80), checked on stored real candles 23–30 Nov |
| Reconciliation | After each close, the day's accepted minutes are compared with Angel's daily candle. Disagreements go to `discrepancies`, labelled **same provider, not independent**. Nothing is corrected. |
| Protective exits | An open position with no trusted candle for 5+ minutes is sent to Telegram ("nothing has been sold"). Its exit waits for the next trusted candle. No price is invented. |

### P1/P2 foundations: point-in-time evidence warehouse (`services/data/evidence.py`)

- **Raw documents:** append-only, SHA-256 fingerprinted, size-bounded.
- **Observations:**
  - fields: entity, instrument, metric, value, unit, currency, period, effective date, publication time, first-seen,
    retrieval, known-at, source URL, document id, revision, previous revision, parse method, quality, limitations, licence
    and expected freshness;
  - a changed value is a new revision; old values stay;
  - `as_of(T)` answers "what VEGA could have known at T".
- **Vintages:** a source that publishes vintages sets `vintage_at`, so a value is used only from the date it became
  official.
- **Relationships:**
  - stored only with an exact quote found in the stored filing;
  - a named counterparty must appear in that quote;
  - a percentage needs its denominator;
  - anonymous concentration stays anonymous.
- **Earnings surprise:** computed only against an expectation known before the release, from a labelled source.
- **Source registry:** 12 sources with owner, documentation, access route, licence, cost, rate limit, delay, coverage,
  fallback and run health.
- **Fetcher:**
  - contacts only **operator-authorized** sources, and only their listed https hosts;
  - spaces requests and retries with backoff;
  - logs rate limits and outages as failures and writes no data for them.
- **Ingestion:** `nseql evidence-sync`, `evidence-authorize`, `evidence-sources`. Daily ingestion runs at 07:00–08:30 IST
  only, never during the session.
- **Isolation:** trading modules cannot import any of this. The bias audit's source scan was extended, and a test checks it.

### Interface and assistant

- **Data Observatory** (on the Data page): sources, authorization, last attempt, coverage, licence; refused candles by
  reason; discrepancies; stored series.
- **Ask VEGA:**
  - Macro and rates questions are answered from the warehouse, and every claim is labelled *observed fact*,
    *calculation*, *contradiction* or *missing*, with source, publication time, known-as-of and limitations.
  - "Why did X move" questions answer that **the cause is not established**, rather than reading cause into timing.

## Sources contacted (2026-12-01, from the cloud environment)

| Source | Result | Records |
|---|---|---|
| ECB SDMX API (`data-api.ecb.europa.eu`) | HTTP 200, real data | 60 observations: INR/EUR and USD/EUR reference rates, 20 Oct–30 Nov 2026 |
| US Treasury daily par yields (`home.treasury.gov`) | HTTP 200, real data | 3,192 observations: 14 tenors, 2 Jan–30 Nov 2026 (blank tenors kept as missing, not 0) |
| MoSPI API (`api.mospi.gov.in`) | HTTP 200, but a Swagger page whose specification could not be loaded | 0: manual import until documented |
| RBI DBIE (`data.rbi.org.in`) | HTTP 200, a web application with no documented API | 0: manual import |
| AMFI (`www.amfiindia.com`) | HTTP 302 to `portal.amfiindia.com`, which is not allowed yet | 0 |
| NSE, BSE, SEBI, NSDL, CDSL, SEC, FRED/ALFRED, CFTC | Not contacted: hosts not allowed, licence, key or contact required | 0 |

These records were ingested into a scratch store in the cloud environment to verify the connectors. The laptop's store
is empty until the operator runs:

```bash
.venv\Scripts\python.exe -m nseql.cli evidence-authorize ecb_exr --operator <name>
```

```bash
.venv\Scripts\python.exe -m nseql.cli evidence-authorize ust_yields --operator <name>
```

```bash
.venv\Scripts\python.exe -m nseql.cli evidence-sync
```

## Acceptance tests

| # | Requirement | Evidence | Status |
|---|---|---|---|
| 1 | Malformed candles quarantined | `test_integrity::test_corrupt_bars_are_quarantined_never_traded` | ✔ |
| 2 | Quarantined candles cannot fill | `test_core_defects::test_suspect_candles_never_fill_an_exit_the_order_waits_for_a_good_candle` | ✔ |
| 3 | Genuine large moves kept | `test_core_defects::test_suspect_bar_rule_keeps_real_moves_and_refuses_day_total_volumes`, plus the real-candle replay 23–30 Nov | ✔ |
| 4 | Conflicting providers → discrepancy records | `test_data_integrity_p0::test_reconciliation_records_disagreements…`; contradiction claims in Ask VEGA | ✔ (only a same-provider reference exists live) |
| 5 | Restart preserves quarantine | `test_data_integrity_p0::test_out_of_session_bars_are_quarantined…_survives_restart` | ✔ |
| 6 | Stale data identified | poller `health()` (existing); `test_open_position_without_a_trusted_price_is_reported_not_sold` | ✔ |
| 7 | Future statements cannot enter history | `test_evidence_warehouse::test_future_and_revised_values_never_reach_an_older_as_of_snapshot` | ✔ |
| 8 | Revisions do not change old snapshots | same test | ✔ |
| 9 | Macro vintages preserved | `test_macro_vintages_are_preserved_and_used_by_their_vintage_date` | ✔ (no real vintage source yet: FRED needs a key) |
| 10 | Every observation links to its raw source | `test_every_observation_links_to_its_raw_source…`; `test_raw_provider_answers_are_kept…` | ✔ |
| 11 | No publication time → not research-eligible | same test | ✔ |
| 12 | Unauthorized sources not accessed | `test_unauthorized_sources_and_hosts_are_never_contacted` | ✔ |
| 13 | Rate limits create no data | `test_rate_limits_and_outages_create_no_data_and_are_logged` | ✔ |
| 14 | Outages degrade gracefully | same test (the other source continues) | ✔ |
| 15 | Supplier links need explicit evidence | `test_relationships_need_exact_evidence…` | ✔ (no real filings ingested) |
| 16 | Anonymous concentration stays anonymous | same test | ✔ |
| 17 | No invented earnings expectations | `test_earnings_surprise_requires_an_expectation_known_before_the_release` | ✔ |
| 18 | Ask VEGA cites evidence for numbers | `test_ask_vega_answers_macro_with_sources…` | ✔ |
| 19 | Ask VEGA shows contradictions | same test | ✔ |
| 20 | Ask VEGA admits insufficient evidence | same test, plus `test_ask_vega_does_not_invent_a_cause…` | ✔ |
| 21 | Ask VEGA cannot modify state | `test_ask_vega_does_not_invent_a_cause_and_cannot_change_anything`; the endpoint is GET-only | ✔ |
| 22 | Malicious content cannot trigger tools | `test_malicious_document_content_is_stored_as_data_only`; scout injection flagging (existing) | ✔ |
| 23 | New intelligence evaluable by ablation | A / B / B0 / placebo framework (`history_validation`, `feature_study`) | **Partial**: no new feature family is ready to ablate. Macro series have no trading feature yet. |
| 24 | Failed hypotheses kept | research registry and integrity ledger (existing tests) | ✔ (existing) |
| 25 | Rejected features cannot influence trading | `test_new_intelligence_cannot_reach_trading_code`; bias-audit scan | ✔ |
| 26 | Lower exposure not labelled better selection | B0 matched control tests in `test_validation_phase` (existing) | ✔ (existing) |
| 27 | Triple RSI operational | `tests/integration/test_discovery.py` | see the regression results |
| 28 | NIFTY 0.4011% operational | `tests/integration/test_discovery.py` (NIFTY level test) | see the regression results. Still unverified on real NIFTY minute data. |
| 29 | Paper account history intact | Additive migrations only (`CREATE TABLE IF NOT EXISTS`); no existing table changed | ✔ by construction |
| 30 | Real money disabled | `LIVE_TRADING_ENABLED=false`; live gate tests (existing) | ✔ |

## Not done in this phase

- **Catalyst intelligence:** event studies and "what is moving and why".
- **Valuation and peers:** P/E, EV/EBITDA and peer tables need an authorized fundamentals source.
- **Data:**
  - FII/DII flows;
  - a supply-chain graph from real filings;
  - earnings and PEAD research on real data.
- **Ablations:** none for macro features yet.
- **Market HUD:** additions such as institutional flows and global context.

**Why these are not done:** each needs either a source the lab is not authorized to automate (NSE/BSE filings, NSDL) or
data that does not exist yet in the warehouse. None of them is stubbed with invented numbers.

## Remaining vulnerabilities

- `bar_suspect` is a heuristic. A provider error with normal-looking volume and a small price shift would pass. The
  reconciliation and raw payloads make such an error visible after the fact, not during the minute.
- The only live reference is the same provider (Angel's daily candle). An operator-supplied bhavcopy would be the first
  independent reference.
- Publication times for ECB and Treasury rows are the documented release schedule, not per-row timestamps. This is
  labelled in each observation.
