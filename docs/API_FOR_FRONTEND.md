# Backend API for the frontend (handoff, 2026-12-01)

The frontend (Next.js app in `apps/web`) is now built separately. This file lists the endpoints added in the evidence,
data-integrity and failure-intelligence phases, and their shapes. All of them are **read-only GET** requests unless
marked POST. Every POST needs the operator token; the viewer token is GET-only.

## Rules the frontend must keep

- **Show only what the API returns.** If a value is `null` or missing, show it as missing ("—", "not enough data",
  "insufficient evidence"). Never show 0, an estimate or placeholder data instead.
- **Show the evidence label** (`evidence`, `limitations`, `source`, `published_at`, `known_at`) next to numbers.
- **Synthetic vs real:** `synthetic: true` / "SYNTHETIC" must stay visible wherever it appears.
- **Never offer a control that enables live trading.** None exists in the API.

## Real-data fixtures for building and tests (`apps/web/tests/`)

| File | Endpoint | Where it came from |
|---|---|---|
| `failure-fixture.json` | `GET /api/failure` | Real live account `live_angelone_100000_r2_v14`, 28 round trips, 27 Nov to 1 Dec 13:14 IST |
| `evidence-fixture.json` | `GET /api/evidence/sources` (`sources`) and `/evidence/series` (`series`) | Real evidence store after ingesting ECB and US Treasury on 2026-12-01 |
| `vega-fixture.json` | Existing VEGA pages | Real code on a synthetic replay (made-up prices) |
| `fixtures.mjs` | Mocks for every endpoint used by the e2e tests | Mixed; see the comments in the file |

## Failure intelligence

### `GET /api/failure`

Returns `{started, criteria, criteria_hash, criteria_frozen_at, dossiers[], portfolio[], system[], suspended[], invalidated[], evidence}`.

**`dossiers[i]`** covers `methodology` = `"whole account"` or one rule family (`orb`, `gap`, `prevday`, `zscore`,
`bollinger`, …). Its fields:

- `round_trips`, `sessions`, `net_inr`, `prospective_round_trips`
- `q1_misleading[]`: `{risk, detail}`, answering "how could this be misleading us?"
- `q2_where_it_loses`:
  - `worst_sessions[]`: `{day, net_inr}`
  - `losing_periods[]`: `{from_peak_after, first_losing_session, trough, recovered|null, depth_inr, sessions}`. This is
    the **historical losing-period table**.
  - `streaks`: `{max_consecutive_losses, current_losing_streak, losing_runs, mean_losing_run}`
  - `heatmap_weekday_hour`: `{rows: ["Mon".."Fri"], cols: ["09:00"..], cells: [{row, col, net_inr, trades, win_rate}]}`.
    This is the **failure heatmap**. A cell missing from `cells` means no trades, not zero.
  - `worst_symbols[]`, `regimes[]` (empty when the regime is not recorded)
  - `tails`: `{worst_trade_inr, expected_shortfall_5pct_inr, worst_day_inr, share_of_loss_from_worst_5pct, skew}`
  - `correlated_losses`: `{sessions, sessions_with_3plus_trades, sessions_where_80pct_lost, days[]}`
  - `risk_of_ruin`: `{probability|null, reason?, method, assumption, sessions}`. When it is null, show the `reason`.
- `q3_stop_conditions[]`: `{id, text, value, n, decided, breached, invalidation?}`. Show "undecided" when `decided`
  is false.
- `q4_restart_evidence[]`: the recovery checklist text
- `q5_invalidation`: text

**`portfolio[]` and `system[]`** are the conditions for levels 2 and 3: `{id, text, value, breached}`.

**`suspended[]`** has `{level: strategy|portfolio|system, target, condition, detail, since, recovery[]}`, where
`recovery[]` is `{check, passed, detail}`.

**`invalidated[]`** lists methodologies that are abandoned for good.

The three levels mean different things and must look different:

| Level | Effect |
|---|---|
| strategy | that family opens nothing new |
| portfolio | the whole account opens nothing new |
| system | emergency: data or record not trusted |

**Exits continue at every level.** Show that explicitly.

### `POST /api/failure/resume`

Operator only. Body: `{level, target, operator, reason (≥10 chars)}`.

- Answers **403** with the failed checks when the recovery checklist does not pass.
- There is no time-based restart. Never show a countdown suggesting one.
- `POST /api/risk/reset` (kill switch) answers 403 while a portfolio or system halt is open.

## Data integrity and evidence

- **`GET /api/data/integrity?day=YYYY-MM-DD`** returns `{started, day, quarantine[], discrepancies[], raw_payloads}`:
  - `quarantine[]`: `{reason, candles, first, last, symbols}`
  - `discrepancies[]`: `{symbol, field, ours, theirs, rel_diff, source, independent, note}`. `independent: 0` means a
    same-provider reference.
  - `raw_payloads`: `{answers, refused, last}`
- **`GET /api/evidence/sources`** returns `{sources[]}`, the registry with `authorized`, `access`, `licence`,
  `last_attempt {status, finished_at, detail}`, `last_success`, `observations`, `coverage_from/to`, `notes`.
- **`GET /api/evidence/series`** returns `{series[]: {source, entity, metric, unit, observations, from, to, last_seen}}`.
- **`GET /api/evidence/observations?entity=UST%2010%20Yr&metric=par%20yield&as_of=<ISO>`** returns the point-in-time
  rows with full provenance (`published_at`, `known_at`, `source_url`, `limitations`, `revision`).
- **`GET /api/evidence/lineage/{obs_id}`** returns an observation, its raw document fingerprint and its previous
  revisions.

## Ask VEGA

`GET /api/copilot/ask?q=…` now also returns:

- `claims[]: {claim_type, text, source?, published_at?, known_as_of?, limitations?}`, where `claim_type` is one of
  `observed fact | calculation | contradiction | missing`. Show the claim type beside each line.
- `interpretation: null`

Questions about why something moved return `intent: "cause"` and start with "The cause is not established".

## My Trading

`GET /api/today` → `account.today_buys`, `account.today_sells`. Show "N buys · M sells", not "trades".
