# Backend — Known Issues

Long-lived issues that affect prod but are out of scope for current PRs.
Each entry has root cause, scope of impact, and remediation options.

---

## Tracked follow-up PRs (out of scope for the 9-PR upgrade rollout)

Operational fixes orthogonal to the upgrade plan. Acknowledged by
operator 2026-05-16. Not blocking PR1 or the 9-PR rollout.

### FU-1 — Wire heartbeats for all 16 registered workers — ✅ CLOSED 2026-05-17
- **Problem**: 12 of 16 workers in `worker_registry.py` are flagged
  `pending_heartbeat=True` — the watchdog cannot tell whether they are
  alive or dead. Verified via `worker_heartbeats` query on 2026-05-16
  (only 4 workers have ever heartbeated).
- **Scope**: Add `record_heartbeat(session_factory, name)` inside the
  main loop of each `pending_heartbeat=True` worker. Pattern visible
  in `ws_keepalive_task`. Remove `pending_heartbeat=True` flag once
  wired.
- **Effort**: ~1 day. Touches ~12 worker modules + their tests.
- **Tracking**: this file (FU-1). See also the "Worker heartbeats" section below.
- **Status**: ✅ **CLOSED** on `feat/fu-1-worker-heartbeats-impl` branch —
  9 H-workers had `pending_heartbeat=True` flags dropped after wiring
  in-loop `record_heartbeat()` calls (status="ok" on success, "error"
  in the exception handler, "ok" + `details={"paused": True}` when
  pause_state is set). 5 N-workers (universe_refresh, universe_sync,
  health_pinger, news_ingest, intermarket_snapshot) gained
  defense-in-depth heartbeats alongside their existing natural-table
  liveness queries — heartbeats catch the case where the worker runs
  fine but the natural query returns no advance (e.g. news_ingest
  ticks return 0 articles). FU-15 (single-shot watchdog state) closed
  alongside: `mtf_cache_prewarm_task` was getting reported as
  `no_signal` (alarming); it now records ONE heartbeat with
  `status="single_shot_completed"` on clean exit and the watchdog
  classifies as `single_shot_completed` (non-alarming) per a new
  4-state machine (starting / single_shot_completed /
  single_shot_never_completed / single_shot_failed). CI gates:
  `test_no_pending_heartbeat_after_fu1` hard-fails if the flag
  re-appears; per-worker static smoke + 4 behavioural propagation
  tests.

### FU-2 — Audit chain v2 — canonical JSONB hashing + alert routing fix + CHAINED_TABLES expansion
- **Problem (a)**: JSONB column tampering not detectable (root cause
  documented below in "Audit hash chain" section).
- **Problem (b)**: Verifier alerts route through `alert_admin` → SMTP,
  but SMTP is not configured in prod — alerts fall back to WARNING
  logs that scroll out within minutes.
- **Problem (c)**: `verifier_scheduler.py CHAINED_TABLES` only walks
  3 of 7 hash-chained tables (`predictions`, `paper_trades`,
  `shadow_trades`). The other 4 (`live_trades`, `brain_decisions`,
  `mode_change_log`, `tax_events`) are written but never verified.
- **Scope (estimated 1-2 days)**:
  1. Add canonical JSONB column hashing at write time: e.g. write a
     `{col}_hash_canonical TEXT` column computed via
     `json.dumps(value, sort_keys=True, separators=(",", ":"))`.
     Verifier hashes the canonical-text column. Trade-off: doubles
     storage for JSONB cells; cheaper than schema-cast-to-TEXT.
  2. Route audit chain alerts to Telegram (matches the operational
     alerting that already exists for self-healing — see
     `app/ops/alerts.py`). Bypasses SMTP requirement.
  3. Extend `CHAINED_TABLES` in `verifier_scheduler.py` to iterate
     `HASH_PAYLOAD_COLUMNS.keys()` automatically (no hardcoded list).
- **Tracking**: this file (FU-2). See also "Audit hash chain" section.
- **Status**: queued; needed before audit chain can be trusted for
  forensics on JSONB-bearing tables.

### FU-3 — Investigate 5-each-in-8-seconds auth_violations pattern
- **Problem**: Today's nightly audit_verifier run (2026-05-16
  02:59:59 — 03:00:00 UTC) produced 10 `audit_chain_broken` rows in
  8 seconds, alternating `predictions:1` and `shadow_trades:1` —
  5 entries per table per second instead of the expected 1 per table.
- **Hypotheses to test**:
  1. Retry storm: `_record_violation` commit fails + something retries.
  2. Multiple verifier task instances running concurrently (would
     manifest as a docker-compose scale issue or duplicate
     `start_audit_verifier_task` in lifespan).
  3. Logging artifact: same DB row visible from multiple async
     iterations.
- **Scope**: read-only investigation — grep `tr-backend` logs around
  03:00 UTC for the verifier's log lines, count how many times
  `_check_all_chains` executed, and trace `_record_violation` paths.
- **Effort**: ~2 hours.
- **Tracking**: this file (FU-3).
- **Status**: queued; low-impact (alerts already silent) but worth
  knowing to inform FU-2's design.

### FU-4 — Investigate telegram_polling user_id fallback masking potential telegram_signals.user_id NULL rows
- **Problem**: `telegram_polling.py:193` uses `row.user_id or user_id`
  defensively. If `row.user_id` is ever falsy (NULL, 0), the
  function kwarg `user_id` silently substitutes. The auto-dispatch
  path (`dispatcher.py:354`) trusts `user.user_id` directly with no
  fallback. The defensive fallback in telegram could be masking a
  data integrity issue in `telegram_signals`.
- **Scope**:
  1. Query for any `telegram_signals` rows where `user_id IS NULL`
     or `user_id = 0`.
  2. If found, investigate root cause (which writer left it
     unset?).
  3. If clean, remove the fallback in a follow-up PR so the path
     fails loudly on missing data.
- **Effort**: ~2 hours investigation + 0.5 day fix if needed.
- **Tracking**: this file (FU-4). Surfaced during PR1 Phase 2
  divergence audit on 2026-05-16.
- **Status**: queued.

### FU-5 — Telegram-approve path loses layer_summary in live_trades.reasoning
- **Problem**: `dispatcher.py:367-371` (auto-dispatch) includes
  `proposal.layer_summary` in the `reasoning` JSON column.
  `telegram_polling.py:206-209` (telegram-approve callback) omits
  `layer_summary` because `telegram_signals.payload` doesn't carry
  it through. Result: telegram-approved live trades have strictly
  less audit/debug info than fully-auto trades.
- **Scope**:
  1. Modify dispatcher's `send_trade_signal_message` to include
     `layer_summary` in `telegram_signals.payload` at write time.
  2. Modify `telegram_polling._place_approved_order` to read it
     back and include in the reasoning dict.
  3. Backfill existing `live_trades` rows: **not possible** —
     the data was never captured at write time.
- **Note**: The key-ordering inconsistency between the two
  reasoning dicts (`{confidence_pct, layer_summary, signal_id}` vs
  `{signal_id, confidence_pct}`) is intentionally NOT addressed
  here — FU-2's canonical JSONB hashing will resolve ordering
  naturally.
- **Effort**: ~0.5 day.
- **Tracking**: this file (FU-5). Surfaced during PR1 Phase 2
  divergence audit on 2026-05-16.
- **Status**: queued.

### FU-6 — Telegram-approve path silently defaults empty inputs_hash when missing from payload
- **Problem**: `telegram_polling.py:210` uses
  `payload.get("inputs_hash", "")`. An empty-string `inputs_hash`
  defeats the audit chain's input traceability — you can't
  reconstruct what inputs led to that trade. The auto-dispatch
  path (`dispatcher.py:372`) uses `proposal.inputs_hash` directly
  (AttributeError if absent — fails loud). For a live-money system
  this is a real audit gap.
- **Scope**:
  1. Verify dispatcher always writes `inputs_hash` to
     `telegram_signals.payload` (it should — `inputs_hash` is
     required on `SignalProposal`).
  2. Query for any existing `telegram_signals` rows where the
     payload doesn't have `inputs_hash`; if found, investigate.
  3. Remove the silent `""` default in `telegram_polling` — make
     it raise `KeyError` if missing.
- **Effort**: ~2 hours investigation + 0.5 day fix.
- **Tracking**: this file (FU-6). Surfaced during PR1 Phase 2
  divergence audit on 2026-05-16.
- **Status**: queued.

### FU-7 — Three pre-existing tests fail on SQLite (CI green on Postgres but local SQLite broken)
- **Problem**: Three tests fail consistently when the suite runs
  against `sqlite+aiosqlite:///:memory:` (the default for local
  dev). All three were added pre-PR1 (SP-2 / SP-3 / SP-3.5 era).
  CI runs Postgres + TimescaleDB and presumably passes these
  tests, so they're "SQLite-incompatible" rather than "broken in
  prod":
    - `tests/integration/test_api_intermarket_route.py::test_get_intermarket_route_returns_latest`
      — added commit `07cf03e` (SP-3.5)
    - `tests/unit/test_ml_checkpoints.py::test_load_active_downloads_and_loads_state_dict`
      — added commit `e9b645a` (SP-2)
    - `tests/unit/test_ratelimit_client.py::test_multiple_named_buckets_routed_by_endpoint_key`
      — added commit `2962c8f` (SP-3)
- **Why this matters now**: PR1's CI matrix verification surfaced
  them. They're NOT introduced by PR1. They make `pytest tests/`
  on a developer laptop fail with 3 errors out of ~2400+ tests,
  which is misleading.
- **Scope**: For each test, either:
  1. Add `@pytest.mark.skipif("sqlite" in DATABASE_URL, reason="postgres-only")`
     decorator, OR
  2. Refactor the test to be SQLite-compatible (preferred if the
     incompatibility is incidental — e.g., a feature the test
     doesn't actually need).
- **Effort**: ~2-3 hours.
- **Tracking**: this file (FU-7). Surfaced during PR1 Phase 6
  flakiness check on 2026-05-17.
- **Status**: queued. Not blocking PR1 — these tests are
  Postgres-only-passing in CI which is what determines mergeability.

### FU-9 — Per-call `httpx.AsyncClient` construction across ~20 modules
- **Problem**: The PR1 latency benchmark (Phase 7) surfaced a 560ms
  cold-construction cost in `httpx.AsyncClient.__init__` loading the
  OS trust store. `compute_mtf_confluence` constructs httpx per call
  when `_http=None`. This pattern is NOT unique to PR1 — the codebase
  uses per-call construction across ~20 modules:
  `binance_live.py`, `binance_filters.py`, `binance_ticker.py`,
  `binance_futures_intermarket.py`, `scanner/batch.py`,
  `news/fear_greed.py`, `news/adapters/cryptopanic.py`,
  `telegram/trade_signals.py`, `ops/telegram_bot.py`,
  `ops/telegram_polling.py`, `ops/telegram_timeout.py`,
  `trading/tax/inr_converter.py`, `ml/validator.py`,
  `api/routes/tab1.py`, `api/routes/admin_test_trade.py`,
  `shadow/worker.py`, `shadow/universe_refresh.py`,
  `data/adapters/twelvedata.py`, `data/adapters/binance.py`,
  `ws/live_prediction.py`, `deps.py`.
- **Steady-state**: After the first construction in a process,
  httpx's trust-store loading is cached — subsequent constructions
  are fast (~µs). Cold cost only bites at process startup or after
  GC cycles that drop the cache. The V-7 latency gate measures
  steady-state and passes with comfortable margin (delta_p50=7.3ms,
  delta_p99=8.8ms vs budgets 50/200ms).
- **Scope**: Audit each call site + decide:
  1. Module-level singleton `httpx.AsyncClient` constructed at
     import time, closed at lifespan teardown.
  2. Or a dependency-injected client passed down from `main.py`
     lifespan (cleaner for testing).
  Pick approach, refactor ~20 files. ~1 day work.
- **Tracking**: this file (FU-9). Surfaced during PR1 Phase 7 V-7
  gate on 2026-05-17.
- **Status**: queued. **Not blocking PR1** — pattern is pre-existing
  + steady-state measurements pass V-7 gate. Should land before any
  latency-sensitive feature in PR2+.

### FU-8 — CI backend job missing `alembic upgrade head` step before pytest
- **Problem**: `.github/workflows/ci.yml` backend job runs pytest
  against the Postgres service container but does NOT run
  `alembic upgrade head` first. PR1's `test_pr1_migration.py`
  (8 tests) introspect live Postgres columns and assume the schema
  is at HEAD. Without the alembic-upgrade step, these tests will
  either fail (missing columns) or produce wrong results.
- **Scope**: Add a step between "Install deps" and "Unit +
  integration tests":
    ```yaml
    - name: Apply alembic migrations
      working-directory: backend
      env:
        DATABASE_URL: postgresql+asyncpg://postgres:testpw@localhost:5432/trading_radar
      run: python -m alembic upgrade head
    ```
- **Effort**: ~15 minutes (single ci.yml edit + verify).
- **Tracking**: this file (FU-8). Surfaced during PR1 Phase 6 CI
  matrix verification on 2026-05-17.
- **Status**: **CLOSED 2026-05-17** by commit `e8513c8` (ci.yml
  edit included in PR1).

### FU-13 — paper_trades table: verify dead, decide delete vs revive
- **Problem**: `paper_trades` is registered as a hash-chained table
  (key exists in `HASH_PAYLOAD_COLUMNS`) but appears unused — 0 rows in
  prod and no active call sites found during PR1 Phase 1 audit. PR1's
  audit-whitelist consistency test (now running on Postgres in CI per
  FU-8 + Fix A) surfaced that `paper_trades.user_id` was unclassified;
  the FU-8-followup commit added it to `NON_HASHED_ALLOW_LIST` to
  match current runtime behavior (no hashing was happening before).
  This leaves `paper_trades` asymmetric with its sibling chained
  tables — `predictions`, `shadow_trades`, `live_trades` all hash
  `user_id`; `paper_trades` does not.
- **Scope**:
  1. Grep for any `insert_with_chain(..., "paper_trades", ...)` call
     sites. Check the worker registry + lifespan startup paths.
  2. **If zero callers**: delete the `paper_trades` table via alembic
     downgrade-or-drop migration; remove from `HASH_PAYLOAD_COLUMNS`,
     `NON_HASHED_ALLOW_LIST`, and `verifier_scheduler.py
     CHAINED_TABLES`. Clean removal.
  3. **If callers exist**: align `paper_trades` whitelist with sibling
     tables — move `user_id` from `NON_HASHED_ALLOW_LIST` to
     `HASH_PAYLOAD_COLUMNS`. This changes hashing behavior on future
     inserts (existing 0 rows unaffected). Document the schema bump.
- **Effort**: ~2 hours.
- **Tracking**: this file (FU-13). Surfaced 2026-05-17 during PR1
  Phase 7 CI cleanup when the audit-whitelist consistency test ran on
  Postgres for the first time and flagged `paper_trades.user_id`.
- **Status**: queued. **Not blocking PR1** — current asymmetric
  classification matches actual runtime behavior exactly; no hashing
  semantics change. FU-13 fixes the underlying dead-or-asymmetric
  question.

### FU-11 — ci.yml has duplicated env blocks across steps; hoist to job level
- **Problem**: The backend job's `Apply alembic migrations` step and
  `Unit + integration tests` step both require identical `DATABASE_URL`
  + `REDIS_URL` + `ENV` env vars (because both load `Settings()` via
  `get_settings()`). Currently each step duplicates the env block. PR1
  shipped a 3-line per-step env addition twice — the FU-8 onion-peel
  pattern: each new step that touches app code requires re-declaring
  the same envs. Future steps that load app modules will hit the same
  trap silently (CI fails on the new step, gets per-step env added,
  next new step trips again).
- **Scope**: Move `DATABASE_URL` + `REDIS_URL` + `ENV` from per-step
  env blocks to `jobs.backend.env` so all steps inherit. Retain
  per-step env only for vars that genuinely differ per step
  (`WORKER_ENABLED: "false"` is pytest-only; `ENV: development` vs
  `ENV: ci` differs between steps and is the only reason a per-step
  override would be needed — pick one consistent value or document the
  divergence).
- **Effort**: ~1 hour including diff review + CI re-run to confirm.
- **Tracking**: this file (FU-11). Surfaced 2026-05-17 when the
  `Apply alembic migrations` step (added by FU-8 close, commit
  `e8513c8`) failed with `redis_url Field required` because only
  `DATABASE_URL` was propagated. Fixed inline with FU-8 follow-up
  commit adding `REDIS_URL` + `ENV: ci` to the alembic step. The
  underlying duplication pattern remains.
- **Status**: queued. **Not blocking PR1** — Fix A landed for PR1 to
  ship cleanly. FU-11 is the permanent fix for the per-step env
  duplication pattern.

### FU-10 — Migration downgrade path is untested on every dialect
- **Problem**: 0 of 8 existing migration tests in
  `backend/tests/db/test_pr1_migration.py` exercise
  `alembic downgrade -1`. Every test asserts the post-upgrade state
  only. PR1's migration introduces 3 DROP COLUMN sweeps + 3 DROP
  INDEX statements + reverse of `live_trades.timeframe`; a future
  migration could silently break the rollback story (e.g., a typo in
  a DROP statement, a missing IF EXISTS, dialect-asymmetric ALTER)
  and CI would not catch it.
- **Scope**: Add `test_migration_downgrade_cleanly` +
  `test_migration_upgrade_downgrade_upgrade_round_trip` that:
  1. `alembic upgrade head` → introspect schema → assert post-state
  2. `alembic downgrade -1` → introspect → assert pre-state
     (7 PR1 cols absent, indexes absent, `live_trades.timeframe`
     absent)
  3. `alembic upgrade head` again → assert post-state matches step 1
  Parametrize over SQLite (in-memory) and Postgres (CI service
  container). Mirrors the round-trip pattern from
  `test_audit_replay_identity.py`.
- **Effort**: ~3 hours.
- **Tracking**: this file (FU-10). Surfaced during PR1 Phase 7 lint
  cleanup on 2026-05-17 (F841 on a dead `is_pg` variable in
  `downgrade()` revealed that the downgrade path had never been
  exercised on either dialect).
- **Status**: queued. **Not blocking PR1** — no production downgrade
  planned. Should land before any future PR that adds a non-trivial
  migration body.

### FU-19 — Live-trade hold-timeout infrastructure missing (PR2 Phase 5 blocker)
- **Problem**: PR2 spec §4.2 (F-1) calls for `SHORT_FUNDING_HALVE_HOLD` to
  halve the max-hold timeout when a SHORT trade's funding rate exceeds
  `SHORT_FUNDING_HALVE_THRESHOLD_PCT`. PR2 Phase 5 plan called for a
  call-graph trace to find the existing hold-timeout enforcement to hook
  into. The trace found **no such infrastructure for live trades**:
  - `app/shadow/exit_monitor.py:7` has `TIMEOUT_BARS=24` hardcoded for
    SHADOW trades only — not configurable, doesn't apply to live.
  - `app/trading/execution/liquidation_monitor.py` is the only worker
    that closes live trades autonomously, and it closes on
    `<10% liquidation buffer`, not on a hold-time timeout.
  - No `expires_at` / `max_hold_hours` column on `live_trades`. No
    timer worker. The spec assumed timer infrastructure that doesn't
    exist.
- **PR2 disposition (superseded 2026-08-14, see below)**: the FLAG and
  the THRESHOLD setting were shipped (`SHORT_FUNDING_HALVE_HOLD: bool =
  False`, `SHORT_FUNDING_HALVE_THRESHOLD_PCT: float = 0.05`). The HOOK
  was deferred — there was nothing to hook into.
- **2026-08-14 update (remediation work order E2)**: `SHORT_FUNDING_HALVE_HOLD`
  and `SHORT_FUNDING_HALVE_THRESHOLD_PCT` have been **removed** from
  `config.py`. They were dead config with zero code references beyond
  the `Settings` declaration itself — a flag with no hook is not a
  rollback lever, just a landmine for a future reader who assumes it
  does something. The underlying infrastructure gap described above
  (no live-trade hold-timeout enforcement) is unchanged and still
  open; this update only removes the two placeholder settings, not
  the problem. If FU-19's timeout infrastructure is ever built, the
  flag/threshold pair should be reintroduced alongside the real hook
  in the same PR — not ahead of it.
- **Scope (estimated 2-3 days)**:
  1. Decide where to enforce live-trade timeouts (new worker that
     polls open `live_trades` and closes on age, OR `expires_at`
     column + extension of `liquidation_monitor` to check both
     liquidation-buffer AND age).
  2. Add a `MAX_HOLD_HOURS` setting (default e.g. 24 to match shadow).
  3. Implement `effective_max_hold_hours(direction, base, funding_pct,
     settings)` per the sketch in
     `docs/superpowers/plans/2026-05-17-pr2-mtf-gate-and-short-safety.md#task-53`,
     reintroducing `SHORT_FUNDING_HALVE_HOLD`/`_THRESHOLD_PCT` at this step.
  4. Wire the helper at the chosen enforcement site.
  5. 4 new tests covering Flag OFF, LONG, SHORT+low-funding,
     SHORT+high-funding cases.
- **Tracking**: this file (FU-19). Surfaced during PR2 Phase 5 trace.
- **Status**: queued; not blocking PR2 (dead flags removed 2026-08-14,
  no observed ops gap).

### FU-18 — staging-verify probe windows mismatched 1h cadence
- **Problem**: The `staging-verify` and analogous prod-side probes
  use criteria designed for 5m/15m continuous cadence systems:
    1. Predictions count: `SELECT COUNT(*) FROM predictions WHERE ts > NOW() - INTERVAL '60 minutes'`
    2. Log signal count: `docker compose logs --tail=500 backend | grep -c 'aggregator_hook'`
  For the production 1h candle cadence, both windows are always
  mis-timed relative to the most-recent prediction batch:
  - The hourly batch is written ~5-10 seconds after each top-of-hour
    candle close. Its `ts` is the candle open time, so the row's
    `ts` is ~1 hour in the past relative to write time.
  - For criterion 1: between hourly closes, `ts > NOW() - 60m` does
    not match any rows. Right after a close, the just-written rows
    have `ts ≈ NOW() - 1h`, still outside the window.
  - For criterion 3: the 500-line tail covers ~5-10 minutes of
    log activity; the hourly aggregator_hook burst is 30+ lines
    in a single second every 60 minutes, almost always outside
    the 500-line window.
- **Evidence**: Hotfix #171 staging verification run 25987406217
  (2026-05-17) showed criterion 1=0 + criterion 3=0 INDETERMINATE
  while Section 4's direct row-inspection query showed 10
  predictions persisted with PR1 analytics populated. Required
  operator override on both criteria. Prod verification run
  25988802156 PASSED criterion 1 strictly via the 2h column
  (window 2h matched the 51-min-old batch) but still failed
  criterion 3 (200-line tail too narrow).
- **Scope**:
  1. Replace criterion 1 query with an id-based monotonic check:
     `SELECT COUNT(*) FROM predictions WHERE id > <baseline_max_id_captured_at_deploy>`.
     The baseline is captured by a pre-deploy probe call or stored
     in a deploy-side marker. Robust across timeframe cadences.
  2. Replace criterion 3 with a time-based log query:
     `docker compose logs --since=60m backend 2>&1 | grep -c 'aggregator_hook'`.
     `--since` is time-bounded, not line-bounded; covers the full
     60-min hourly cycle regardless of activity rate.
  3. Document the design choice in the probe YAML comment so future
     maintainers don't re-introduce the windowing mismatch.
- **Severity**: MEDIUM. Probe gives false-negative INDETERMINATE
  results during 1h-cadence verification cycles, but section 4's
  row data and section 5b's record_pending_validation count remain
  authoritative. No production risk; only verification-workflow
  friction.
- **Effort**: ~2 hours (rewrite both queries, smoke-test against
  staging, document in commit message + probe comment).
- **Tracking**: this file (FU-18). Surfaced during hotfix #171
  verification on 2026-05-17.
- **Status**: queued. **Not blocking** — current probes still
  produce the authoritative answer via Section 4 row inspection;
  the windowing mismatch is friction not breakage. Refactor before
  the next 1h-cadence hotfix verification cycle.

---

---

## Audit hash chain — JSONB column tampering is not detectable

Verified 2026-05-16 during PR1 implementation. The audit hash
chain has structural integrity (prev_hash → row_hash linkage is
cryptographically verified) but does NOT detect tampering of
JSONB column contents.

### Root cause
Postgres JSONB does not preserve write-time key order. When
asyncpg reads a JSONB cell back into a Python dict, the dict
reflects Postgres's internal storage order, which is neither
alphabetical nor write-time-Python-order. Six canonicalization
strategies were tested; none can reproduce the original
write-time `json.dumps(...)` byte output from a JSONB read.

### Affected columns
- `predictions.layer_scores` (JSONB) — 0/95 rows replay
- `shadow_trades.layer_scores` (JSONB) — 3/20 rows replay (the 3
  that pass are empty dicts; serialization is trivial)
- `live_trades.reasoning` (JSONB) — replay depends on contents
- `brain_decisions.observation`, `brain_decisions.action_logits` (JSONB)
- `mode_change_log.gate_snapshot` (JSONB) — replays when NULL
- `predictions.mtf_directions_json` (JSONB — PR1 addition, NOT in
  `HASH_PAYLOAD_COLUMNS`, so unaffected)

### What this means
- An attacker with direct DB write access can mutate a JSONB cell
  and the `audit_verifier` will NOT detect the change.
- The chain link integrity (`Brk=0`) is still meaningful: no rows
  were inserted, deleted, or reordered.
- Non-JSONB column tampering IS detectable.

### Mitigation options (future PR)
1. Hash JSONB columns with canonical form (`sort_keys=True`,
   `separators=(",", ":")`) at write time, stored to a
   `{col}_hash_canonical TEXT` column. Verifier hashes the
   canonical column.
2. Cast JSONB columns to TEXT in schema. Loses JSONB query
   benefits.
3. Accept JSONB tamper-undetectability and add an explicit row
   integrity column at write time.

Tracking: queued as a future PR. Not in scope for the 9-PR
upgrade rollout.

### Why this was not detected earlier
`ARCHITECTURE.md §13` implied the hash chain provides
tamper-evidence on all columns. This was an inherited assumption,
never independently verified until PR1 implementation forced the
replay-identity check.

### Production evidence (2026-05-16)
The `audit_verifier_task` HAS been running nightly at 03:00 UTC.
It HAS been finding "chain breaks" the entire time:

- **`auth_violations` table has 559 `audit_chain_broken:*` rows**
  spanning many months of nightly runs.
- **Today's run (2026-05-16 02:59:59 — 03:00:00 UTC) recorded
  10 violation rows** alternating between `predictions:1` and
  `shadow_trades:1` (5 each in 8 seconds — the loop pattern is
  worth a separate investigation; suggests retry-on-commit or
  multiple verifier task instances).
- Alerts are routed to `alert_admin` (SMTP), but **SMTP is not
  configured in prod** (per memory `worker-watchdog-system`) —
  alerts silently fall back to WARNING log lines, which then
  scroll out of the 200-line tail before any operator reads them.
- `audit_verifier_task` is in `worker_registry.py` with
  `pending_heartbeat=True` — by design no heartbeat alerts. The
  watchdog cannot tell whether the task is dead or alive.

All 559 historical "breaks" are inferred to be JSONB-canonicalization
false positives, not actual tampering. The PR1 replay-identity
probe (run 25961889343) confirmed the prev_hash→row_hash chain
linkage is intact for every row.

---

## Audit verifier — only 3 of 7 chained tables are walked

`backend/app/ops/verifier_scheduler.py CHAINED_TABLES` (line 52-107)
lists only `predictions`, `paper_trades`, `shadow_trades`. The
audit hash chain is also written for `brain_decisions`,
`mode_change_log`, `live_trades`, `tax_events` (confirmed via
`backend/app/trading/preflight.py:206-207` and direct call-site grep).

**These 4 tables are NEVER verified by the nightly task** — neither
their chain linkage nor their content hashes are checked.

### Why this matters
- `live_trades` and `tax_events` are particularly sensitive (live
  Binance order audit trail, tax-authority defensibility). They
  are hash-chained at write time but their chain is never validated.
- `brain_decisions` and `mode_change_log` similar concern.

### Remediation
Trivial — extend `CHAINED_TABLES` in `verifier_scheduler.py` to
include the 4 missing tables, with their column lists matching
`HASH_PAYLOAD_COLUMNS` in `app/db/audit.py`. The new whitelist-aware
`verify_chain` already handles them correctly (the PR1
`audit-replay-verify` probe exercised all 7 successfully).

Caveat: extending the verifier WILL cause it to find the same
JSONB-canonicalization "false breaks" on `brain_decisions.observation`,
`brain_decisions.action_logits`, `mode_change_log.gate_snapshot`,
`live_trades.reasoning` once they have non-trivial content. Until
the JSONB-tampering hole (above) is fixed, those "breaks" will
flood `auth_violations` similar to today's predictions/shadow_trades.

Tracking: queued as a separate future PR. Either:
1. Walk all 7 tables now and accept the additional false-positive
   logging (since alerts already silent), OR
2. Fix the JSONB hashing first (above) then extend `CHAINED_TABLES`.

---

## Worker heartbeats — ✅ CLOSED 2026-05-17 (was: 12 of 16 registered workers never beat)

**Status**: ✅ Closed on `feat/fu-1-worker-heartbeats-impl`. All 18
workers in the registry now emit `record_heartbeat()` from their main
loop or (for `mtf_cache_prewarm_task`) on clean single-shot exit. The
`pending_heartbeat=True` flag has been removed from every entry; the
new `test_no_pending_heartbeat_after_fu1` regression test prevents
the flag from reappearing. See the FU-1 entry above for the closure
summary. The historical snapshot below is preserved for context.

---

### Historical snapshot (pre-FU-1, 2026-05-16)

`backend/app/ops/worker_registry.py` declares 16 workers. Querying
`worker_heartbeats` table (2026-05-16 12:35 UTC) shows only **4**
workers have ever recorded a heartbeat:

| Worker | Latest beat | Status |
|---|---|---|
| `prediction_validator_task` | 2026-05-16 12:35:39 UTC | ✅ active |
| `scanner_batch_task` | 2026-05-16 12:35:39 UTC | ✅ active |
| `worker_watchdog_task` | 2026-05-16 12:34:31 UTC | ✅ active |
| `ws_keepalive_task` | 2026-05-16 12:34:29 UTC | ✅ active |

The other 12 are marked `pending_heartbeat=True` in
`worker_registry.py`. Per the docstring at
`worker_registry.py:39-47`: this is by-design, watchdog skips
staleness alerts for them. But it means the watchdog has **no way
to tell whether they're alive or dead**.

Particularly noteworthy for `audit_verifier_task`: its DB-write
side-channel (`auth_violations` rows) confirms it IS running, but
without a heartbeat the watchdog can't distinguish "running fine"
from "crashed silently" from "task object never created".

### Affected workers (pending_heartbeat=True)
- `live_worker` (stateful)
- `shadow_worker` (stateful)
- `audit_verifier_task`
- `news_cleanup_task`
- `intermarket_cleanup_task`
- `liquidation_monitor_task` (stateful)
- `telegram_poller_task` (stateful)
- `auto_promote_task`
- The 4 newly-added ones in PR1 (if applicable per PR1 spec)
- (others depending on snapshot)

### Remediation
Each worker needs a `record_heartbeat(session_factory, name)` call
inside its main loop. Pattern visible in `ws_keepalive_task`. Then
remove `pending_heartbeat=True` flag from `worker_registry.py`.

Tracking: queued as a future PR. Not blocking for PR1 because PR1
adds new workers explicitly marked `pending_heartbeat=True` to
match existing pattern (single-shot prewarm) or wires heartbeat
inline (TTL-refresh).

---

### FU-21 — Stateful-worker auto-restart with state migration
- **Filed**: 2026-05-18 (carved out of PR9 scope per operator decision)
- **Severity**: MEDIUM
- **Depends on**: FU-1 heartbeats (✅ DONE), PR9 self-healing supervisor foundation (in flight)
- **When to schedule**: After Phase 1 ops hygiene sprint completes (~late 2026-05-29). Can ship before or after PR5.

#### Problem
PR9 ships Telegram alert routing for stateful-worker critical alerts,
but does NOT auto-restart stateful workers (`live_exit_monitor`,
`liquidation_monitor`, `telegram_poller`, `ws_keepalive` children).
These workers hold in-flight state — open positions being monitored,
telegram update cursor, child task statuses — that would be lost on
a naive restart.

Current behavior (post-PR9): watchdog detects stateful-worker silence
→ Telegram alert → operator manually restarts. This works but requires
human availability for stateful-worker failures. Auto-restart would
close the last gap in the self-healing story.

#### Scope
Design a state-migration protocol:
- **(a) Pre-shutdown**: snapshot worker state to a
  `stateful_worker_snapshots` table (`worker_name`, `snapshot_at`,
  `state_json`, `schema_version`).
- **(b) Restart**: worker loads snapshot, validates schema_version,
  resumes from snapshot point (e.g., telegram_poller picks up the
  cursor; live_exit_monitor re-loads open trades; ws_keepalive
  re-subscribes its child symbols).
- **(c) Watchdog**: after detecting stateful-worker silence, trigger
  snapshot (from the LAST known good heartbeat's accompanying state)
  + restart instead of alerting only. Telegram alert still fires for
  audit but the action is automated.
- **(d) Tests**: per-worker snapshot/restore round-trip; watchdog
  integration test that simulates a crash and asserts auto-restart
  resumes the loop.

#### Effort
~3-4 days (design + per-worker snapshot serializers + watchdog
integration + tests).

#### Why MEDIUM not HIGH
Current alert + manual-restart path is functional. Operator availability
risk is what FU-21 mitigates, not data loss — the live_trades table
itself doesn't depend on the monitor's in-memory state to stay
consistent (it's reconciled from Binance position queries each tick).

---

### FU-31 — /open-positions has no fallback polling

**Status**: open · **Discovered**: 2026-05-20 (PR10.8 investigation)
**Severity**: LOW (operator-visible dashboard staleness; no data risk)

#### Symptom
`useOpenPositionsLive` refetches `/api/v1/bot-status/open-positions`
ONLY on:
- WebSocket events (`shadow_position_opened`, `shadow_position_closed`),
- Manual `refetch()` calls, or
- Hard refresh.

There is no time-based polling on this endpoint (unlike `/per-asset`
which polls every 60s as of PR10.5 T-UI.2). If a WS event is dropped
(server restart mid-session, network blip, client tab backgrounded
through a close event), the Open Positions card silently stales and
the operator may not notice for hours.

#### Scope
Add a low-priority 60s `setInterval` refetch to `useOpenPositionsLive`
as belt-and-braces. Match the existing PR10.5 pattern used for
`usePerAssetStats`: configurable `pollIntervalMs` prop with 0-disables,
in-flight guard, cleanup on unmount.

#### Effort
~1 hour. Frontend-only. No backend or DB changes.

#### Why LOW not MEDIUM
WS is the primary source and works in steady state. This is a
defensive fallback for edge cases. PR10.5's healer (FU-28) already
detects stale ticks; this just adds a self-correcting refresh on
top.

---

### FU-32 — SHADOW_SPOT_BLACKLIST is misnamed

**Status**: cosmetic follow-up · **Discovered**: 2026-05-20 (PR10.8 Inv2)
**Severity**: LOW (naming confusion, not a bug)

#### Symptom
`Settings.SHADOW_SPOT_BLACKLIST` (PR10.7) was added to filter symbols
that fail `/api/v3/ticker/price` BATCH calls (EDENUSDT, LUNCUSDT,
PAXGUSDT, XAUTUSDT, UUSDT). But Inv2 of PR10.8 confirmed that at
least UUSDT IS priceable on Binance SPOT via klines + WebSocket — the
shadow worker fetches `/api/v3/klines?symbol=UUSDT` every ~70s with
200 OK, and `publish_pnl_tick` emits price updates from those candles.
So "SPOT blacklist" is misleading: the symbols are batch-API-incompatible,
not actually unpriceable.

#### Scope
Rename `SHADOW_SPOT_BLACKLIST` → `TICKER_BATCH_BLACKLIST` (or similar)
in `app/config.py`, `app/data/binance_ticker.py`, `app/shadow/universe.py`,
related tests, and the frontend mirror in `OpenPositions.tsx`. Update
the comment block above the list to describe semantics accurately.
PR10.8 also documents this in the Inv2 commit chat.

#### Effort
~30 min. Pure rename + comment update. No behavior change. No tests
beyond compile-time renaming.

#### Why LOW
Just a misnomer. The filter does what it's supposed to do (avoids
batch 400) and the WS-tick path correctly fills Now/P&L for the
listed symbols when they trade. Operator confusion was the only
downside; the PR10.8 tooltip + ⓘ icon already mitigate the user-facing
ambiguity.

---

### FU-33 — Slippage circuit-breaker (FIDAUSDT-class outliers)

**Status**: open · **Discovered**: 2026-05-20 (PR-DIAG-1.5 Q2)
**Severity**: MEDIUM (single-symbol tail-risk; observable in shadow today, real-money risk if flipped to fully-auto without guardrail)

#### Symptom
PR-DIAG-1.5 Q2 surfaced a FIDAUSDT trade on 2026-05-18 05:00:00 UTC that
hit its stop-loss with a realized pnl_pct of **-14.50%** vs the
expected SL distance of roughly -1.45% (10x slippage past SL). Cause:
the candle that triggered the SL had a low far below the SL price —
crypto thin-liquidity gap. The strategy's expected-loss math
(`SL_ATR_MULT=1.5`) assumes the close-on-touch model holds; for
thin-book symbols at unfortunate moments, it doesn't.

Concrete row from Q2:
```
FIDAUSDT  LONG  entry=0.02492  SL=0.02131  TP=0.03215
  closed 18h after open
  pnl_pct = -14.502  (expected at touch: ~ -1.45)
```

This single outlier was 10x worse than the next-worst SL in the same
window. Two of the three FIDAUSDT STOP_LOSS exits in the 30d window
showed the same pattern (-14.5%, -6.9%, -4.8% vs an expected baseline
of ~-1.5%).

#### Scope
Add a runtime "slippage circuit-breaker" gate that fires when a closed
trade's realized SL pnl_pct exceeds expected by a factor of N (default
3x). Behavior on trip:
- Mark the symbol as cooldown'd in `shadow_cooldowns` for a configurable
  duration (default 24h).
- Log WARNING + record_heartbeat on a new `slippage_circuit_breaker`
  worker name so the watchdog picks up repeated trips.
- Operator gets visibility in the Per-Asset Stats card (potential FU
  for the UI side).

For real-money trading the breaker should be more aggressive (the
realized 10x slippage on a single LONG is unacceptable on a leveraged
fully-auto position).

#### Effort
~1-2 days. New module under `app/core/gates/` mirroring the PR-strategy-1
`entry_quality` pattern. Wires into `shadow_worker._maybe_close_position`
on the SL exit branch. Plus a new Settings field for the multiplier +
cooldown duration. No DB migration (uses existing `shadow_cooldowns`
table).

#### Why MEDIUM not HIGH
Today the bot is in `mode=manual`, so the only impact is shadow-data
quality (one outlier biases the symbol's WR + avg_pnl_pct stats badly
— FIDA's avg SL is -8.74% vs the rest of the universe at -0.5% to
-2%). When real-money trading flips on, this becomes HIGH — recommend
shipping FU-33 before `AUTONOMOUS_TRADING_ENABLED=True`.

#### Out of scope for PR-strategy-1
PR-strategy-1's entry-quality gate is preventive (don't open low-score
LONGs / any SHORTs). FU-33 is reactive (cooldown the symbol after
demonstrated bad slippage). Different category — separate PR.

### FU-34 — `ohlcv` table is empty (0 rows ever); no persisted candle history

**Impact.** Any historical-path research (MFE/MAE, drawdown replay, entry-timing
analytics) requires on-demand Binance kline fetches — the `ohlcv` table exists
but was never populated by any worker. A `LEFT JOIN ohlcv ON ...` silently
returns empty rather than raising, so a query that assumes the table has data
will produce a misleading zero result. Discovered 2026-07-28 during the Phase 1
MFE study; workaround pattern in `backend/scripts/mfe_mae_curve.py` (fetch klines
on demand via the public SPOT `/api/v3/klines` endpoint — no auth required, well
under Binance rate limits at sequential-200ms cadence). Not a fix target;
recorded so the next author doesn't lose an hour to it.

### FU-35 — `p_win` column is 100% NULL; `predict_p_win` never implemented

**Impact.** `shadow_trades.p_win` has been NULL for every trade since PR1
shipped. Root cause: `backend/app/core/scoring/p_win_calibrator.py:predict_p_win`
is a documented PR1 stub that always returns None (see module docstring —
"PR5 will replace"). PR5 was never fully implemented. Sibling PR1 columns are
partially populated: `effective_score` and `realized_vol_20d` are 89.7% NULL
(compute-path failures on newer symbols lacking 20d history); `mtf_agreement`
and `funding_directional_adj` populate reliably (~83% for fdadj).

Discovered 2026-07-28 during Phase 1 MFE study; the `pwin-threshold-whatif`
probe works because it refits isotonic in-memory on demand — analysis-time
calibrator is the operational workaround. Aug 3-10 dual-axis validation (score
deciles × p_win bands) uses this same refit approach in `pwin_threshold_whatif.py`;
no fix required to run the validation.

Fix path (if operator wants persistent p_win column populated): implement PR5
per the docstring — sklearn isotonic fit-and-persist per direction, nightly
refit worker, lazy-load at predict-time. Non-trivial (~1-2 days). Only affects
trades opened AFTER deploy; historical NULLs stay NULL.

**PR5 deferred (operator ruling 2026-07-28):** analysis-time calibrator
(via `pwin_threshold_whatif` in-memory refit) is the operational workaround
for Aug 3-10. PR5 real implementation not worth 1-2 days plus soak for the
~50-100 rows that would populate inside the validation window. Recorded here
as a capability gap to revisit after the Aug decision.

**Evidence hierarchy for Aug 3-10 (operator ruling 2026-07-28):**
- **`entry_score`** — primary (stored ground truth on every trade).
- **`p_win`** — corroborating only. Because every p_win result this project
  has ever produced comes from an in-memory refit on a small validation
  split (stored p_win has ALWAYS been NULL), p_win MUST NOT be the
  tiebreaker if the two axes disagree. Note: the July [0.24-0.35] p_win-band
  contradiction — where a specific window looked profitable in the
  isotonic-refit output — falls in this category and cannot on its own
  override an entry_score-axis finding.

### FU-36 — `effective_score` + `realized_vol_20d` are analytics-only (89.7% NULL is a gap not a bug)

**Verified 2026-07-28** in response to the Phase 1 MFE-study question of
whether the ~90% NULL rate on these two columns represents a live-behavior
bug. It does not.

**Trace (read-only, dev tip 2026-07-28):**
- Producer: `backend/app/core/predictor.py:406-407` calls
  `compute_realized_vol_20d(_bar_list)` and `compute_effective_score(final.score, realized_vol)`.
  Both are wrapped in a `try/except → log.exception → None` fail-open at
  predictor.py:403-410. Values are then packed into a tuple at :671-672 and
  attached to the Prediction object at :715-716.
- Consumers of the STORED `shadow_trades.effective_score` column: **none**
  in any decision path. It's written by `payload_builders.build_shadow_trade_payload`
  (payload_builders.py:198), and never re-read. Grep of `effective_score` in
  `backend/app/**` returns only the write path (payload builders, worker attach,
  persistence, live_prediction pass-through) plus API schema output.
- Consumers of the STORED `shadow_trades.realized_vol_20d` column: **none**.
  Same story — write-only column.
- The dispatcher entry-quality gate at `backend/app/core/gates/entry_quality.py:184-215`
  has a LOCAL variable named `effective_score` (line 188) initialized from
  `entry_score` and adjusted by Layer-2 pattern boost/penalty. **This is
  NOT the stored column** — it's a different computation with a colliding
  name. The gate reads `entry_score` (populated on every trade), never the
  stored `effective_score`. Naming collision is a readability trap but not
  a live-behavior bug.
- `realized_vol_20d` feeds `compute_effective_score` at vol_normalization.py:83
  (returns None if rvol None per :106) — but the downstream `effective_score`
  it produces is only stored, never gated on.

**Why the 89.7% NULL rate on both.** Correlated failure: same compute path
(`realized_vol` → `effective_score`) so nulling one nulls the other. Root
cause is `compute_realized_vol_20d` requires ≥20 daily bars derived from
the input bar list; the input is the predictor's in-memory bar buffer.
Every backend recreate resets in-memory buffers; prod recreated ≥5 times
in the 6 days preceding this finding (see FU-35 companion investigation).
Bars accumulate from that point at ~24/day; a symbol needs ~20 days of
continuous subscription post-recreate to accumulate 20 daily closes. This
correlates with the FU-35 KEEPALIVE_TOP_N fleet-rotation hypothesis: symbols
that rotate in and out of top-20 don't accumulate continuous history.

**Verdict.** 89.7% NULL on effective_score + realized_vol_20d is an
**analytics gap** (missing observability data), NOT a live-behavior bug.
No fix required for live trading; if operator wants continuous stored
history, the fix would be to make the vol computation source-of-truth-agnostic
(e.g. compute from on-demand Binance klines rather than in-memory buffer).

### FU-37 — Shadow cooldown is PER-TIMEFRAME, no cross-TF check, no per-symbol concentration limit

**Discovered 2026-07-30** while investigating a 4× −5% COTIUSDT cluster over
9 hours (2026-07-29 → 2026-07-30) that dragged the top-20 60d avg from
+0.228%/trade to +0.0822%/trade.

**Trace:** `SHADOW_COOLDOWN_HOURS = {"1h": 4.0, "15m": 4.0}` at
`backend/app/config.py:84`. `set_cooldown` at `backend/app/shadow/worker.py:453`
fires after every close. `shadow_cooldowns` table PK is
`(user_id, symbol, timeframe)` — so a `(COTIUSDT, 1h)` cooldown does NOT
block a `(COTIUSDT, 15m)` new open. Grep of `backend/app/shadow/**` and
`backend/app/trading/**` for `concentration | max_per_symbol | MAX_PER_SYMBOL`
returned zero hits — **no per-symbol concentration limit exists at all**.

**Observed exploit:** COTIUSDT ran 4 concurrent-lane stop-outs in 18h
(1h: 2253, 2270; 15m: 2271, 2302) plus 1 earlier TP win (15m: 2247).
Each individual open was LEGAL under per-TF cooldown, but the aggregate
lost -20% on one symbol in less than a day.

**Interaction with live path (CORRECTED 2026-07-30 via settings-check
probe on running container):** `LIVE_COOLDOWN_ENABLED = True` on prod
(overridden in operator's `.env`; the `config.py:114` default `False`
does NOT apply on the running container). Live cooldown is per-symbol
(no timeframe column on `live_cooldowns`); live path is 1h-only per
fleet-cap ratification (`KEEPALIVE_TIMEFRAME = "1h"`, singleton also
1h). So live has EXACTLY ONE cooldown lane per symbol, and a stop-out
on COTI blocks all further COTI entries for `LIVE_COOLDOWN_HOURS_BY_
OUTCOME['stop_loss'] = 8h` — matching shadow's per-TF 4h for the 1h
lane and being STRICTER than shadow because live has no separate 15m
lane to re-enter through.

**Direction of bias (corrected):** shadow's cross-TF re-entry cluster
(4× COTI −5% in 18h across 1h+15m) CANNOT happen in live. Live is
1h-only + per-symbol cooldown. So **shadow OVERSTATES live tail-loss
frequency**, and the shadow-side baseline is PESSIMISTIC for live
(not optimistic as earlier stated).

**Standing rule established 2026-07-30**: live capacity expansion is
gated on shadow demonstrating positive net edge, never on measurement
speed. See `docs/superpowers/decisions/2026-07-30-live-capacity-
expansion-rule.md` when written; memory `live_capacity_expansion_rule`.

**Fix candidates (still not scheduled, but the ranking changed):**
1. Cross-TF cooldown on the SHADOW side — extend `shadow_cooldowns` PK
   to `(user_id, symbol)` only, OR add a cross-TF check that treats any
   cooldown row for the symbol as blocking all TFs. This aligns shadow's
   measurement with live's actual behavior — makes shadow a better
   proxy for what live would do. Non-urgent unless shadow-vs-live
   accuracy becomes a decision blocker.
2. Per-symbol concentration limit on shadow (max N losses per rolling
   window before hard blacklist). Same rationale as (1).
3. Live cooldown parity: ALREADY IN PLACE — this correction supersedes
   the earlier "flip LIVE_COOLDOWN_ENABLED=True" candidate.

Sequencing: not a live-blocker (mode=manual today). Not a blocker for
Aug-3-10 either (Aug 3-10 CANCELLED per operator 2026-07-30). Only a
blocker for shadow-vs-live proxy accuracy, and that's dominated by the
signal-earns-its-own-fees finding, not this cooldown asymmetry.

### FU-38 — Asymmetric SL cap / uncapped TP (informational, not a defect)

**Verified 2026-07-30** during Q1 investigation of the -5% SL floor
hypothesis (see FU-37 for the COTI trigger context).

**Formula** at `backend/app/shadow/engine.py:167-168` (LONG):
```
sl = max(entry - 1.5*ATR, entry * 0.95)     # closer stop wins → 5% cap
tp = entry + 3.0*ATR                         # UNCAPPED
```

Nominal R:R = 2.0:1 (3×ATR / 1.5×ATR) when ATR is small. When ATR
exceeds 3.33% of entry (`1.5×ATR > 0.05`), the 5% floor binds → SL is
tighter than nominal 1.5×ATR while TP stays at unbounded 3×ATR distance.

**Top-20 60d empirical split (n=179, gate 0.36, LONG):**

| group | n | WR% | avg_pnl | avg_sl_dist | avg_tp_dist | realized_RR | -5% floor hits |
|---|---|---|---|---|---|---|---|
| atr_bound (1.5×ATR≤5%) | 167 | 28.7 | -0.064 | 1.21% | 3.10% | 2.41:1 | 0 |
| cap_bound (1.5×ATR>5%) | 12 | 33.3 | +2.123 | 5.23% | 20.30% | 3.93:1 | 6 |

**COUNTERINTUITIVE**: the cap-bound cohort is currently PROFITABLE
despite the -5% floor because uncapped TP delivers big wins on the
6/12 non-stopped trades (avg ~+9%/win). The asymmetry is accidentally
favorable in the aggregate 60d window.

Caveats: n=12 is thin. The 6/12 -5% floor hits include the recent 3×
COTIUSDT cluster (FU-37); the "positive avg" is dominated by 6
historical big TP wins with high variance.

**Not a strategy defect. IS a variance amplifier.** Any decision
touching the cap should acknowledge the cap_bound cohort's 4× wider
TP distance and 6× wider R:R range vs the atr_bound cohort. Removing
or widening the SL cap would degrade the currently-profitable
cap_bound cohort — the fix candidate is more nuanced than "widen the
stop".

### FU-39 — Live per-symbol open-position check missing — ✅ FIXED-BY PR (pending merge)

**Class-1 SAFETY defect**, live-money. Discovered 2026-07-30 during
repeat-signal position-upgrade investigation.

**Root cause**: the only position gate in `dispatcher.dispatch` was
GLOBAL — `if user.open_positions_count >= user.max_concurrent_positions`
at `backend/app/trading/execution/dispatcher.py:~882`. `open_positions_count`
comes from `glue.build_user_context` which counts `SELECT count(*) FROM
live_trades WHERE user_id=:u AND status='open'` across all symbols.

**Failure mode**: with `max_concurrent_positions=5` and 0-4 slots used,
a second approved signal on a symbol already open could reach
`_place_live_order` / `_place_approved_order`, which calls
`place_with_sltp` and lays a NEW market entry + a NEW SL/TP pair on
the same Binance position. Because `place_with_sltp` uses
`closePosition=true` on the SL/TP, the newer (higher) stop covers
the DOUBLED position, so a routine wick can prematurely liquidate the
older entry at 2× size. Prior known win-loss asymmetry in the same
class (BANKUSDT repeat-signal cluster) was hypothesized to be signal
confirmation but is at least partially explained by this defect.

**Fix**: new `symbol_position_gate.get_open_position_trade_id` — pure
read-only `SELECT id FROM live_trades WHERE user_id=:u AND symbol=:s
AND status='open' LIMIT 1`. Called from BOTH:
- `dispatcher.dispatch` (pre-card, before the global max-concurrent
  check) — emits new `blocked_symbol_position_open` DispatchOutcome
- `telegram_polling._place_approved_order` (approve-time Phase 0b,
  before any Binance call) — logs warning with same outcome name and
  returns None; no live_trades row inserted, no order placed.

Defense-in-depth at both sites because a card can be sent, the
operator can tap Approve minutes later, and in the interim a
different signal or manual trade may have opened a position on the
same symbol.

**Regression coverage**:
- `tests/unit/test_symbol_position_gate.py` — 7 cases including fail-
  open on DB error, ignores closed / pending / different-symbol /
  different-user rows.
- `tests/unit/test_trading_dispatcher.py::test_blocked_when_symbol_already_has_open_position`
  — seeds open row + asserts blocked outcome AND that no
  `telegram_signals` card row was written.
- `tests/unit/test_trading_dispatcher.py::test_allowed_when_open_position_is_different_symbol`
  and `::test_allowed_when_only_closed_row_on_symbol` — negative
  cases.
- `tests/unit/test_telegram_polling.py::test_place_approved_order_blocked_when_symbol_has_open_position`
  — seeds pre-existing open + asserts no Binance stub call and no
  new live_trades row.

**Error policy (split by caller)**:
- Pre-card gate — **fail-OPEN** on DB error. A card is only a
  notification; operator is still the approval step. Backstopped
  by the GLOBAL max-concurrent gate + the approve-time gate below.
- Approve-time gate — **fail-CLOSED** on DB error. Distinct outcome
  literal `blocked_position_check_failed` (separate from
  `blocked_symbol_position_open`) so the operator can distinguish
  a verification failure from a real duplicate. Asymmetric cost
  rationale: missed trade ~= zero cost (net-zero edge, signal
  recurs); doubled position = 2× risk on one symbol with an
  undesigned exit level, at the moment the system is least healthy.
The helper `get_open_position_trade_id` itself does NOT swallow
exceptions — callers own their policy via try/except wraps.

### FU-40 — W4 flow-features fire-and-forget tasks bypass the rate limiter — ✅ FIXED

**2026-08-14 update (remediation work order B4)**: fixed. The no-`http=`-
override (production) path in `update_flow_cache` now routes through the
same `RateLimitedClient` singleton `app.data.adapters.get_intermarket_adapter()`
already uses for `premiumIndex`/`openInterestHist`, sharing one coordinated
Binance Futures weight bucket instead of spinning up an unmanaged client per
call. Shipped dev `#450`, pending main cherry-pick after soak. The
"problem"/"blast radius" sections below are kept as the historical record of
what was wrong; the fix section describes what shipped.

**Problem**: `app/data/ratelimit.py`'s `RateLimitedClient` (token-bucket,
Binance-response-header-aware) is the app's real rate-limiting
mechanism, and `update_flow_cache`'s own docstring says it "reuses an
injected httpx.AsyncClient when provided (preferred in the shadow
worker to reuse the shared connection pool)". In practice the shadow
worker's actual call site never injects one:
`backend/app/shadow/worker.py:399` —
`_aio.create_task(_upd_flow(candle.symbol))` — passes only `symbol`.
`update_flow_cache` (`app/core/features/flow_features.py:82-84`) falls
back to `http = httpx.AsyncClient(timeout=_TIMEOUT)`, a fresh unmanaged
client per call, with no shared bucket and no coordination across
symbols.

**Blast radius**: this fires once per symbol on every 1h candle close
(`if tf == "1h"`), i.e. one unmanaged client + 3 concurrent Binance
Futures GETs (`globalLongShortAccountRatio`,
`takerlongshortRatio`-class endpoint, OI history) per symbol, for the
whole shadow universe (~30-46 symbols per the 2026-08-06 system-truth
run), all within the same few seconds at the top of every hour — a
burst the app's own rate limiter exists specifically to smooth out.

**Why not yet a real incident**: current call volume is small — 3
endpoints × ~30-46 symbols (per system-truth's `shadow_trades`/
`predictions` distinct-symbol counts) ≈ 90-138 calls in the same
few-second burst once per hour, far under Binance's published limits
even unthrottled — and each
`update_flow_cache` call independently catches + logs (DEBUG) any
network/parse error without crashing the worker — a 429 here just
leaves that symbol's flow_feature_snapshots row partially null for one
hour, not a cascading failure. Flagged by the operator (2026-08-06,
system-truth follow-up) as "worth a line in KNOWN_ISSUES — harmless
now, but the kind of thing that bites at scale": as the shadow universe
grows or Binance tightens limits, this burst pattern has no backoff and
no shared budget with the rest of the app's Binance traffic.

**Fix (not yet scoped/authorized)**: the shadow worker doesn't currently
hold a long-lived client either — its own kline-seed fetch
(`worker.py:203`) opens a scoped `async with httpx.AsyncClient() as
http:` per call, same pattern. A real fix needs a genuinely shared,
worker-lifetime `RateLimitedClient` instance threaded into both the
kline-seed path and `_upd_flow(candle.symbol, http=...)`, not just
patching the one call site.

### FU-41 — SHADOW_15M_ELIGIBLE_FOR_PROMOTION: real-authorization gap — ✅ FIXED

**Class-2 defect**, real-money-adjacent authorization path. Discovered
2026-08-06 (defect sweep, TIER 3).

**Root cause**: `SHADOW_15M_ELIGIBLE_FOR_PROMOTION` (`config.py:92`,
default `False`) was only ever read by `app/api/routes/bot_status.py`'s
`/promotion-gate` endpoint — a **read-only dashboard display**.
`app/trading/promotion.py::compute_gates_from_db`, the function that
actually computes the gate snapshot for both real mode-upgrade paths, had
no timeframe parameter at all. Mode upgrades always included 15m shadow
trades regardless of the flag, in TWO real authorization call sites:
- `app/trading/auto_promote.py::evaluate_user` — the daily automated
  manual → telegram-approve → fully-auto promotion (`auto_promote_task`)
- `app/api/routes/me.py:332` — the manual, TOTP-gated `PATCH
  /me/trading-mode` upgrade endpoint

`bot_status.py`'s own comment claimed the display "mirrors promotion.py
gate logic... so the display matches what the actual authorization check
will see" — true for `direction_filter`, false for the timeframe filter.

**Fix**: `compute_gates_from_db` gained an `exclude_timeframes: list[str]
| None` parameter (same parametrized `NOT IN` pattern
`bot_status.py::_select_trades_since` already used). Both real call sites
now derive `exclude_timeframes = None if
_cfg.SHADOW_15M_ELIGIBLE_FOR_PROMOTION else ["15m"]`, mirroring the
existing `direction_filter` derivation from `DISABLE_SHORT_SIGNALS`
immediately above each call site.

**Regression coverage**: `tests/unit/test_promotion_timeframe_filter.py`
— SQL/param wiring, metric correctness with a blended 1h+15m fixture,
composition with `direction_filter`, and both `evaluate_user` branches.
`tests/unit/test_auto_promote.py`'s SQLite fixture predated the real
`timeframe` column on `shadow_trades` — added it (seeded `'1h'`, matching
its existing trades) so the new `NOT IN` predicate doesn't break on a
stale test schema.

**Live-execution caveat — this is the actual blocker to record**: per the
2026-08-07 worker-heartbeat census, `auto_promote_task` has **zero beats
ever** — `AUTO_PROMOTE_TO_TELEGRAM_ENABLED` and
`AUTO_PROMOTE_TO_FULLYAUTO_ENABLED` have both been off for the entire
project history. This fix has therefore never executed against real
data. **Before either `AUTO_PROMOTE_TO_*` flag is ever enabled**: run a
staging dry run (or at minimum the `/promotion-gate` endpoint against
real prod shadow_trades with both flag values) to confirm
`exclude_timeframes` behaves as expected against the real data shape,
not just the SQLite fixtures above.

**Re-confirmed 2026-08-14** (remediation work order C2, independent
worker-heartbeat census re-run): `auto_promote_task` still shows **zero
beats ever** in prod's `worker_heartbeats` table — the finding above
has not gone stale. Also fixed a separate, pre-existing bug in the
ops-debug `settings-check` probe: it was reading
`AUTO_PROMOTE_TO_TELEGRAM_ENABLED`/`AUTO_PROMOTE_TO_FULLYAUTO_ENABLED`/
`AUTONOMOUS_TRADING_ENABLED` in the wrong case (the real `Settings`
fields are lowercase), so every prior probe run silently reported
`NOT_SET` regardless of the actual value — fixed in `#449`.

### FU-42 — SHADOW_COOLDOWN_HOURS diverged dev (0.5h) vs main (4.0h), never reconciled

**Discovered**: 2026-08-14, remediation work order session, while
auditing dev/main for drift.

**Root cause (git-confirmed)**: PR3 (`#189`, 2026-05-18) originally
shipped `SHADOW_COOLDOWN_HOURS: dict[str, float] = {"1h": 0.5, "15m": 0.5}`
identically to both dev and main (commits `7d31206` / `c646f47`) — 0.5h
matched the pre-PR3 `COOLDOWN_MINUTES=30` module constant. Then PR #286
(`fix(shadow): TIMEOUT-before-SL bug + 5% SL cap + 4h cooldown`,
`18d6f73`, **2026-07-14, merged directly to main only**) bumped the
value to `4.0` for both timeframes as an incident-driven safety fix,
bundled with the same PR's 5% SL cap change. PR #286 was never
back-merged to dev — `git log origin/dev -G'SHADOW_COOLDOWN_HOURS' --
backend/app/config.py` shows only the original PR3 commit, nothing
after. This predates the "same-day back-merge" standing rule
(established 2026-08-14, same session as this finding) by exactly one
month, so it wasn't caught by that discipline — it simply predates it.

**Current state**: dev = `0.5h` (the stale, pre-incident-fix value),
main/prod = `4.0h` (the intentional, incident-motivated value). **main's
value is correct** — nothing here should be "fixed" by moving main
toward dev's number.

**Risk**: this is a landmine, not a curiosity. If dev's `0.5h` ever
reaches main via an unrelated promotion (nobody specifically intends to
touch this setting, it would ride along silently), shadow's cooldown
between re-entries on the same symbol/timeframe drops 8x. That directly
changes shadow's trade rate and re-entry behavior **mid-flight during
the active breakeven-variant measurement**, breaking measurement
continuity with everything already collected — exactly the class of
change the variant measurement cannot tolerate.

**Action taken**: none to the setting itself (explicitly out of scope
while the breakeven-variant measurement is running — this is a
shadow-behavior-affecting value). Added a pre-promotion check to
`backend/docs/PROMOTION_CHECKLIST.md` (new) requiring any dev→main
promotion to diff shadow-behavior-affecting settings and either confirm
no unintended change or explicitly flag one.

**Status**: open, informational — no code change queued. Revisit if/when
dev and main are due for a full settings reconciliation, or the
breakeven-variant measurement concludes and shadow-side changes are
back on the table.

### FU-43 — 24h quote volume does NOT imply order-book depth (standing caution)

**Discovered**: 2026-08-14, Phase 4 (futures signal coverage) liquidity-floor
research.

**Finding**: fetched real Binance USDT-M futures order-book depth and
spread for the top 30 futures-only-by-24h-volume symbols. Several
symbols carrying **$100M–$1.1B in 24h quote volume still had under
$50k of resting depth within 0.5% of mid**:

| Symbol | 24h qvol | Spread (bps) | Depth within 0.5% |
|---|---|---|---|
| AKEUSDT | $1,113,431,376 | 3.95 | $28,286 |
| APRUSDT | $305,318,997 | 1.89 | $46,724 |
| CYSUSDT | $244,863,941 | 3.36 | $34,825 |
| VELVETUSDT | $178,677,903 | 4.26 | $26,240 |
| BTWUSDT | $109,562,774 | 0.99 | $35,695 |

By contrast, established symbols in the same sample (HYPEUSDT,
1000PEPEUSDT, XMRUSDT) carried $52M–$294M volume with $172k–$3M depth
— an order of magnitude more resting liquidity per dollar of volume
traded. High 24h volume reflects **churn**, not standing order-book
depth; a large trade or fast move can walk through a thin book
regardless of how much notional traded that day.

**Why this matters beyond Phase 4**: any current or future logic in
this codebase that uses 24h volume alone as a liquidity/tradability
proxy — universe ranking, symbol allowlists, position sizing caps —
is measuring the wrong thing for "can this be exited without slippage
right now." Phase 4's liquidity floor (see the Phase 4 design spec)
checks quote volume AND spread AND resting depth together specifically
because of this finding; volume-only filtering would have passed
AKE/APR/CYS/VELVET/BTW despite each having a real risk of slippage on
exit.

**Action**: none required today — no existing volume-only filter in
this codebase currently gates trade eligibility (today's universe
selection and `SHADOW_SPOT_BLACKLIST` are not volume-threshold-based).
Recorded here so this isn't rediscovered: any future liquidity-adjacent
gate should check depth/spread directly rather than treating volume as
a proxy for either.

**Status**: informational, no code change.

### FU-44 — Telegram leverage-cap risk control was silently unenforced by its own display math (FIXED)

**Discovered**: 2026-08-20, Phase 4 Task 18 card review #2.

**Finding**: `render_message`'s "Leverage: Nx (math: max safe Xx, capped
at 10x for risk profile)" text was computed independently of the real
leverage decision. `dispatcher.py` picks the actual leverage via
`recommended_leverage(hard_cap=user.max_leverage_cap)` — the real
per-user risk cap — but `render_message` recomputed its own display math
with a hardcoded `125`-then-`_DEFAULT_HARD_CAP(10)` sequence, completely
disconnected from that real cap. The `+1×` keyboard button's clamp had
the identical bug (hardcoded `10`, not the real cap). Nothing
server-side re-validates leverage on the adjust-callback path
(`trade_signals._re_render_and_edit` takes the callback's leverage
straight through) — meaning the `+1×` button's clamp was the ONLY
actual enforcement point for a user's real leverage cap.

**Why this matters**: this is a risk control, not a cosmetic display
bug. `users.max_leverage_cap` defaults to 10, which is why it was
harmless in practice — the hardcoded value and the real default
happened to coincide. If `max_leverage_cap` were ever lowered below 10
(single-operator today, but the column and the `/me` profile endpoint
already support per-user customization), the `+1×` button would have
silently let leverage climb back up to 10 anyway, exceeding the
configured risk cap with no error, no warning, and a display line that
would have confidently — and wrongly — claimed the shown number WAS the
enforced cap.

**Action**: fixed in PR #499 (2026-08-20). Threaded the real `hard_cap`
through `render_message`, `build_signal_payload` (persisted so the
adjust/re-render path can read it back instead of falling to the module
default), and both real `dispatcher.py` call sites. `+1×` button now
clamps against the real cap. New regression tests cover the threading
end-to-end, including the persisted-payload re-render path.

**Status**: ✅ **CLOSED** by PR #499.

### FU-45 — Telegram chart_url deep-link (with ghost-candle overlay) is a never-built capability, not a broken one

**Discovered**: 2026-08-19/20, Phase 4 Task 18 card review.

**Finding**: every real Telegram signal's "🔗 View on chart with ghost
candle" link was built as `chart_base_url + "/tab1/{symbol}/{timeframe}
?signal={id}"`. `chart_base_url` is grep-confirmed to never be set to a
real value anywhere in the codebase or config — it defaulted to `""` at
every layer in the call chain — so this link has always been a broken
relative path on every real signal ever sent. Deeper than a missing
setting: the frontend doesn't use path-based routing at all
(`useHashRoute`, hash-fragment routes like `#/live-prediction?...`), so
`/tab1/{symbol}/{timeframe}` doesn't match any route the frontend could
ever serve, even with a real base URL configured. This was written
assuming a router architecture the frontend was never actually built
with.

**Interim fix**: `chart_url` now points at Binance's own futures chart
for the symbol instead of the never-built in-app deep link
(`https://www.binance.com/en/futures/{SYMBOL}`, verified live against
two different real symbols before wiring in). No ghost-candle overlay,
no in-app deep link; just a correct, working link to a real chart on
the exchange the operator already trades on. New `CHART_BASE_URL`
setting makes the base configurable without a code change. The card's
own copy was reworded to match ("View chart on Binance" instead of
"with ghost candle").

**Real fix, deliberately NOT scoped here**: an in-app chart view with a
ghost-candle overlay is a genuinely new capability — the frontend has no
such page today — not a bug fix. Building it for real needs: (a) an
actual hash-route + query-param design, (b) a `CHART_BASE_URL`-shaped
setting pointing at the app's own frontend instead of Binance, (c) a
real chart-rendering surface that consumes L8's ConvLSTM ghost
predictions, which currently only feed the scoring layer and are
flag-gated off in prod (PR #406) — no UI anywhere consumes them today.
Logged here as a candidate future feature. May be worth building later;
does not block Phase 4 or anything else.

**Status**: interim fix ✅ **CLOSED**; the real in-app deep-link feature
is open, unscoped, not queued.

### FU-46 — pattern_stats had never written a single row since it shipped (FIXED)

**Discovered**: 2026-08-20, Phase 4 card-review pattern-layer investigation.

**Finding**: `layer-value-isolation`'s measurement found L2 was the one
layer showing a real, cross-window-consistent signal, but its
`historical_accuracy` weighting (`app/core/scoring/layer2_patterns.py`)
had been running on the flat `PRIOR_ACCURACY=0.5` default for every
pattern, always — real observed win rates for the same patterns spanned
17.4%-38.5% in the same data. Root cause was THREE compounding bugs in
`app/ml/patterns.py`, none of them a crash:

1. **Schema mismatch.** `_extract_patterns` looked for
   `layer_scores["L2"]["patterns"]` as a flat string array — a schema
   that never shipped. Written against the SP-0/SP-1 stub era's assumed
   shape for SP-2's not-yet-built L2 layer; SP-2 shipped a different
   real shape (key `"2"`, patterns nested inside a JSON-encoded `notes`
   string, each pattern a dict keyed by `"id"`) and this was never
   updated to match — confirmed against two payloads captured directly
   from production, not hand-written fixtures (the original test's own
   hand-written fixture matched the same imagined schema as the buggy
   code, which is exactly how this shipped wrong without failing CI).
2. **Never scheduled.** `update_pattern_stats` was never wired to any
   worker anywhere in the application — full-history repo search found
   it referenced only by its own definition and its unit test.
3. **Broken join.** The query joined `predictions p ... ON t.signal_id
   = p.inputs_hash` — but `shadow_trades.signal_id` is a standalone,
   self-generated id (`app/shadow/engine.py::_gen_signal_id`) with zero
   relationship to `predictions.inputs_hash`. Confirmed against real
   data: 3,736 shadow_trades carry a signal_id, 45,622 predictions carry
   an inputs_hash, exactly ZERO ever matched.

**Action**: all three fixed. `_extract_patterns` reads the real shape
(tests use real captured production payloads, including a genuinely
truncated one — `layer2_patterns.NOTES_MAX_CHARS=500` cuts off `notes`
mid-object on bars with enough pattern fires). `update_pattern_stats`
now reads `shadow_trades.layer_scores` directly — no join needed, since
it's already populated from the same prediction at trade-open time.
New `pattern_stats_refresh` worker (same shape as `p_win_refit`,
registered with a heartbeat so the healer can see it stop — the whole
reason this went unnoticed for months). Backfilled from full trade
history in one shot rather than waiting months for fresh data to
accumulate (the job recomputes from scratch on every run by design, so
the backfill is just its first real run, not special-cased logic).

**Lookahead caveat, documented in code at both the writer and reader**
(`app/ml/patterns.py`, `app/core/scoring/layer2_patterns.py`):
`pattern_stats.accuracy` reflects ALL history up to its last refresh,
recomputed from scratch each time — valid for live/forward scoring, but
using it to score a trade from BEFORE that refresh in a backtest is
lookahead bias.

**L2's live scoring does NOT read the real rates yet** — deliberate,
separate, operator-gated follow-up. Populate + report the delta first;
wire to live scoring only after that's reviewed.

**Status**: ✅ **CLOSED** (schema + scheduler + join + backfill). Live
scoring wiring is a separate, not-yet-authorized follow-up.
### FU-47 — universe_sync_task: real 02:00 UTC failure + unexplained bulk universe_history update

**Discovered**: 2026-09-03, during Stage 2's T+24h checkpoint, chasing
down a `worker_heartbeats` row showing `universe_sync_task` at
`last_status='error'`.

**Premise correction first**: `universe_sync_task` (`app/data/universe_sync.py`)
writes `universe_history` — a daily exchange listing/delisting diff,
unrelated to which coins are actively served. It is NOT the mechanism
that decides the live coin list; that's `live_fleet_universe`'s cohort
classifier (`app/shadow/live_fleet_universe.py`, promoted #540), which
was separately confirmed healthy (fresh snapshot, 3 populated cohorts)
in the same checkpoint. An operator hypothesis that this heartbeat was
"a monitoring blind spot on the component that decides the coin list"
was reasonable given the name but does not hold once the actual write
target is traced — logged here so it isn't re-litigated.

**What IS real and still open**:

1. `universe_sync_task`'s own scheduled loop (`run_universe_sync_loop`,
   `wake_at_utc_hour=2` — i.e. 02:00 UTC daily, sleep-then-sync) ran on
   schedule today and its attempt genuinely failed
   (`log.error("sync_universe(%s) failed: %s", ...)` fired — confirmed
   by the heartbeat's own `last_status='error'` at `2026-09-03 02:00:29
   UTC`, not inferred from staleness alone). The underlying exception
   was not recoverable from available probes — backend log retention
   didn't reach back that far by the time this was investigated (~17h
   later), and no `healer_findings` row exists for it (no detector
   currently watches per-worker heartbeat status directly). Needs
   either same-day log capture next time it fires, or a targeted
   healer check added.

2. Separately, `universe_history` showed a bulk update (1362/1516
   `binance` rows, 569/589 `binance-futures` rows — 90-97%) at
   `2026-09-03 19:08:1x UTC`, tightly correlated with a backend
   container restart at that exact time. This does NOT match
   `universe_sync_task`'s own code, which sleeps until the next 02:00
   UTC before ever calling `sync_universe` — it should not have run at
   19:08 at all. Exhaustively checked for another caller: `main.py`'s
   startup sequence (only starts the scheduled task, no direct call),
   `app/api/routes/admin_adapters.py` (a manual-trigger endpoint,
   nothing found that calls it automatically), `app/shadow/
   universe_refresh.py` (a same-era, similarly-named but genuinely
   different task — writes `asset_universe`, not `universe_history`,
   also sleep-first), `worker_registry.py`/`worker_supervisor.py`
   (registration/liveness only, no sync trigger), `preflight.py` (no
   reference to either function), `deploy.yml` (no reference despite
   `git grep -c` initially reporting matches — a direct Python
   string-search of the same file content found zero, confirming the
   `-c` count was a tool artifact in this environment, not a real
   match; worth remembering next time `git grep -c` and `git grep -n`
   disagree). The actual writer remains unidentified.

**Impact**: low. Neither issue affects the live coin list or trading
behavior — `universe_history` is bookkeeping. Kept open rather than
closed-as-explained because "a component erroring on schedule, plus an
unexplained write from an unknown caller" is a real gap in
understanding this worker's actual runtime behavior, not merely an
ugly-but-harmless heartbeat.

**Status**: open, low priority, no fix. Next step if picked back up:
capture backend logs live through a 02:00 UTC run (rather than
reconstructing after the fact), and/or instrument `sync_universe`'s
exception log line with more context (which adapter, which step) so a
future failure is diagnosable without guessing.

### FU-48 — SCORING REGIME BOUNDARY at 2026-09-05T09:18:32Z (pattern_stats briefly fed live L2)

> **CORRECTION, 2026-12-11.** "Live L2" here means the SHADOW worker's
> scoring. The live dispatch lane has never used a fitted accuracy, not
> even in this window: see FU-54.

**Split any analysis spanning this timestamp.** For a 48-minute window
on 2026-09-05, live L2 scoring on the **15m** lane used real
`pattern_stats` accuracies instead of the flat `PRIOR_ACCURACY` 0.5 it
had used for the table's entire prior existence. 15m is ~77% of shadow
trades, so a query spanning 09:18:32Z will silently mix two scoring
regimes.

| | |
|---|---|
| Regime change ON | 2026-09-05 **09:18:32Z** (`pattern_stats_refresh` first run) |
| Regime change OFF | 2026-09-05 **10:06:41Z** (deploy of #551) |
| Affected lane | 15m only. 1h was never affected (`max_n_samples`=20, below even the old threshold of 50) |
| Affected patterns | 11 `(symbol, pattern)` rows crossing `n_samples >= 50` |
| Magnitude | multiplier 0.5 -> 0.14-0.33, i.e. 28-66% of prior, uniformly downward |

**How it happened** -- this is the generalisable part. `pattern_stats`
had never held a row since it shipped (FU-46), so
`PatternStatsLookup.get` returned `PRIOR_ACCURACY` for every pattern
and the multiplier at `layer2_patterns._weighted` cancelled uniformly.
The lookup itself had been wired into live scoring all along
(`predictor` -> `live_prediction` / `shadow.worker` via
`_pattern_stats_cache`). "Not wired" was only ever true in the sense
that the table was empty. Stage 3 (#542) registered the
`pattern_stats_refresh` worker (#507), which ran 9 seconds after boot
and wrote 3,578 rows -- activating a live read path by populating its
source, with no code change to the scorer at all.

**PROCESS RULE (operator, 2026-09-05):** "not wired" must mean THE CALL
DOES NOT EXIST -- never "the call returns a default". A lookup that
returns a neutral prior from an empty table is a live dependency
waiting for data, and populating its source IS the activation. Apply
this test before classifying anything as dormant.

**Measurement impact: NONE, verified.** The 30 September breakeven
paired read is unaffected. Zero trades were *opened* during the window
-- the only positions opened in it (TAOUSDT, ENSOUSDT, WLDUSDT, all at
10:00:00Z) are 1h, which never had a warm row. Six variant rows were
*recorded* inside the window, but they belong to base trades opened 18
minutes to 21 hours before it, and the variant replay is a pure
function of the base trade's own bar path under an alternate exit
rule -- it never touches L2. Recording time is the wrong test; entry
time is the right one. No observations need excluding.

The one residual that cannot be measured away: a 15m signal
*suppressed* by the down-weighting during those 48 minutes would be
invisible by construction -- a missing trade, not a droppable row.
Three 15m closes fell in the window; at the observed 15m rate
(~2.2/hr) that is ~1.75 expected opens against 0 observed, which is
unremarkable noise (p~0.17) and negligible against a 150-trade target.

**Current state (SUPERSEDED 2026-09-08 -- see FU-49)**: the hold was
resolved on measurement. The threshold is now scoped per timeframe:
15m enabled at 50, 1h and everything else deliberately inert. What
follows described the hold while it was global. The 3,578 rows remain written and
`pattern_stats_refresh` keeps running, so data accrues for whenever the
wiring decision is taken on its merits. Reverting to 50 re-activates
the behaviour and MUST be treated as a deliberate scoring change with
its own measurement, not a cleanup.

**Corrected alongside this entry**: the `pattern-stats-backfill-delta`
ops-debug probe carried three claims this event falsified -- it quoted
`COLD_START_THRESHOLD=50`, said "pattern_stats is not yet backfilled on
prod", and asserted the lookup was "not wired into live scoring". That
last one was the same false belief described above, sitting in the
description of the probe most likely to be run when investigating this
exact subject. All three are fixed in the same change as this entry
rather than merely noted here.

### FU-49 — pattern_stats hold RESOLVED for 15m on measurement; 1h deliberately still inert

**Second scoring regime boundary.** Read alongside FU-48, which records
the first (2026-09-05T09:18:32Z) and the process rule that came out of
it.

FU-48 left `COLD_START_THRESHOLD` at `100_000` to neutralise an
unintended activation. That was a HOLD, not a resting state: #507's
populator kept writing rows (3,578 and growing) that nothing read. Left
alone it would have meant the fix we shipped did nothing, forever.
Resolved 2026-09-08 on measurement.

**The measurement.** Decision-flip screen on prod, recomputed with
`layer2_patterns.score()`'s own formula (`sum(s*c*acc)` per side,
`tanh(raw/3.0)`, `NEUTRAL_BAND=0.05`) against real stored pattern fires
from `shadow_trades.layer_scores`:

| metric | value |
|---|---|
| Closed 15m trades measured | 474 |
| Direction flips | **9 (1.899%)** |
| Direction REVERSALS (L->S or S->L) | **0** |
| Mean absolute score shift | 0.0137 |
| Max absolute shift | 0.0413 |
| L2 score SD | 0.2875 -> 0.2798 |
| Trades exceeding B2's 0.0127 bound | 170 of 474 (36%) |

Seven of the nine flips are neutral-boundary tips (L<->N, N<->S) --
marginal signals crossing `|squashed| < 0.05`. Nothing changes from buy
to sell.

**THIS IS A CORRECTNESS CHANGE, NOT A MEASURED IMPROVEMENT.** Do not
read it as the latter. L2 does not separate strong from weak at
n=3,865 (-0.101 vs -0.165, 0.64 sigma), so we CANNOT verify that better
inputs to L2 produce better outcomes. What is being fixed is a weight
that is objectively wrong: the warm rows carry real accuracies of
0.14-0.33, and weighting a 14%-win-rate pattern at a flat 0.5 is the
defect. That the correction is right does not make it a demonstrated
gain.

**B2's "zero flips, max shift 0.0127" described STAGING, not prod.** It
does not reproduce here -- the mean shift alone exceeds its stated
maximum and 36% of trades clear it. Do not carry that figure forward.

**1.9% is a FLOOR, not a point estimate.** Trades whose stored L2 notes
were truncated mid-JSON by the pre-#545 bug are excluded (474 measured
of 770 affected) and skew older. `NOTES_MAX_CHARS` also caps stored
fires, dropping the WEAKEST first -- so the recomputation understates
shift slightly, in the optimistic direction.

**Why the threshold is scoped by TIMEFRAME rather than restored
globally.** 1h is live dispatch AND the breakeven-variant population,
mid-measurement, with the n=150 read due ~2026-09-14. Highest 1h row
sits at n=23; fastest observed accumulation is 11 fires/28 days, which
projects a crossing of 50 around mid-November -- the exact FU-48
failure, scheduled for a future date. A global restore would have
deferred that risk behind an alert someone has to remember to look at.
Scoping it means enabling 1h requires editing
`COLD_START_THRESHOLD_BY_TIMEFRAME`, which is a deliberate act. The
unsafe state cannot be reached by a number quietly growing.

Caveat on the projection: the rate was measured over 28 days on the
current universe. Stage 1's expansion and item 0's non-established
opens (first ones 2026-09-05) could raise the 1h fire rate. Even at
double the fastest observed rate the crossing lands well past
mid-September, but it is a reason to watch rather than to trust ten
weeks as a guarantee.

**WATCH (opportunistic, alert band 35):**
`SELECT MAX(n_samples) FROM pattern_stats WHERE timeframe='1h';`
At >=35, the 1h DECISION is becoming available. It no longer signals a
silent activation -- the scoping prevents that -- it signals that a
choice is due.

**PRECONDITIONS BEFORE ENABLING 1h.** A number crossing 35 or 50 is NOT
sufficient. All of these must be true first:

1. The breakeven-variant n=150 read is BANKED (see
   `2026-07-30-breakeven-stop-mechanic-design.md`). Nothing perturbs
   that lane for a correctness improvement we cannot verify.
2. Criterion #2 has what it needs from the 1h population.
3. A FRESH decision-flip screen on 1h data. The 15m result above does
   NOT carry across -- different symbols, different accuracies,
   different fire mix, and 1h flips would land on live dispatch rather
   than shadow-only.
4. Its own before/after observation window on merge, treated as a
   deliberate scoring change exactly as this one was.

### FU-50 — historical cohort retag: DECIDED, will NOT run. Read the boundary rule instead.

**Status: CLOSED as a decision, not deferred.** Do not re-open this as a
task. If you are here because `symbol_source` looks wrong on old rows,
the rule below is the answer.

**THE RULE.** `symbol_source` before each table's boundary is the
pre-fix uniform default and carries NO INFORMATION. From the boundary
forward it is computed by the pure classifier and is real. The
boundaries differ per table, because the threading reached each one at a
different point -- a single global date would be wrong:

| table | boundary | what landed |
|---|---|---|
| `predictions` | `ts >= 2026-09-03 18:00 UTC` | Stage 2 threading |
| `telegram_signals` | `sent_at >= 2026-09-03 20:00:23 UTC` | same deploy, first card |
| `shadow_trades` | `opened_at >= 2026-09-05 12:30 UTC` | item 0 / Stage 5 |
| `live_trades` | never | live is BTC/USDT only; no non-established row exists |

`predictions`' boundary reads ~1h EARLIER than Stage 2's 19:07 UTC merge
because `predictions.ts` is the candle's OPEN time, not its close. The
18:00 candle closed at 19:00 and its batch was written after the 19:08
restart. That offset is the documented ts convention, not a discrepancy.

Verified from the rows rather than inferred from the merge: 55,244
prediction rows exist before the boundary and `SELECT DISTINCT
symbol_source` over them returns exactly one value,
`established_top20`. Zero variation, as expected for a uniform default.

**WHY NO RETAG.** Re-derived against prod (the previously-cited
61,080/15,504 figures were STAGING and do not describe prod):

| table | total | would change | UNRESOLVABLE |
|---|---|---|---|
| predictions | 63,425 | 14,506 | 11,017 |
| shadow_trades | 5,058 | 1,047 | 778 |
| telegram_signals | 2,570 | 567 | 392 |
| **total** | **71,066** | **16,120 (22.7%)** | **12,187 (75.6% of changes)** |

**12,187 rows cannot be classified at all.** The classifier's 2nd and
3rd branches both turn on "does a spot pair exist", and prod never
recorded historical spot-pair status. Only symbols inside the
73-symbol frozen baseline UNION the 78-symbol current
`live_fleet_universe` snapshot are resolvable; every historical symbol
outside that union is not.

**Inferring them from current `exchangeInfo` was CONSIDERED and
REJECTED as fabrication.** Spot-pair status changes over a four-month
window, so most inferences would be right and some silently wrong, with
nothing marking which. "Mostly right, unmarked" is strictly WORSE than a
known-stale value: a stale value announces itself, a plausible guess
does not.

**UNIFORMLY STALE BEATS PARTIALLY CORRECTED.** "Everything before date X
is the pre-fix default and carries no information" is a one-line rule
anyone can apply. "Some corrected, some inferred, some stale" is not
statable at all. That is the whole argument, and it generalises beyond
this table.

**NO CONSUMER EXISTS.** The breakeven read is 1h live-eligible and does
not split by cohort. Criterion #2's data begins when item 0 landed on
2026-09-05, so it never touches pre-fix rows. Live dispatch and the
Telegram banner are forward-only. Nothing reads historical cohort tags.

**AND IT COULD NOT ANSWER ANYTHING ANYWAY.** At sigma=2.75% an unpaired
historical cohort split needs n in the thousands PER ARM to separate.
There is no precision here for anyone to spend, so perfect tags would
buy nothing even if they were free.

**If a future consumer genuinely needs historical cohort tags**, the
honest path is a new column recording classifier output going forward,
never a backfill of the existing one -- so that "computed" and "unknown"
stay distinguishable rather than being merged into a single ambiguous
field.

---

## FU-49 — `evaluate_challenger`'s first-checkpoint auto-pass (open)

**Filed 2026-10-21. Not urgent; operator-initiated only. Filed so it is
not discovered a third time.**

`app/ml/champion_challenger.py::evaluate_challenger` documents, and
implements, the same hole that #571 just closed on the training path:

> *"The first-checkpoint case (no active champion) auto-passes for both
> metrics — the bootstrap path stays the same."*

With zero `is_active=TRUE` rows there is **no quality check at all** —
whatever is offered becomes champion. #571 fixed this for
`tools/ml/register_brain.py` (the nightly cron path) by requiring an
explicit `--allow-bootstrap-activation`, defaulting off. This consumer
was deliberately left alone at the time because it is reached only via
the `admin_rl.py` HTTP route, i.e. a human is already asking for the
promotion, and because it is **shared with `ml_checkpoints`** (SP-1
ConvLSTM, `metric="mae"`), which would need its own test surface.

**Why it still matters:** prod currently sits at zero active RL
checkpoints by design, which is exactly the state that makes this
branch live. Anyone promoting by hand from the admin route gets no gate.

**Shape of the fix when it is taken:** mirror #571 — an explicit opt-in
parameter defaulting to refuse, surfaced as a distinct outcome
(`bootstrap_blocked`) rather than a silent pass, with a guard test that
drives the real path at zero active rows and asserts nothing activates,
mutation-checked. Do **not** add a quality bar on Sharpe: it scales
with `sqrt(holdout_size)` and drifts negative as data accumulates
regardless of model quality (id=62 scored −7.02), so a threshold on it
would be a check that cannot fail for the right reason.

### The four-consumer enumeration (the reason this is filed at all)

The `OBS_DIM` 54→53 change in #456/#463 had **four** consumers. It
guarded one:

| consumer | guarded by |
|---|---|
| inference — `app/rl/checkpoints.py::load_active_checkpoint` | #456 ✓ |
| training warm-start — `tools/ml/train_brain.py::maybe_warm_start` | #570 — had failed 64 consecutive nights |
| promotion gate — `tools/ml/register_brain.py` bootstrap branch | #571 — installed an untested champion |
| **shared gate — `champion_challenger.evaluate_challenger`** | **this entry, open** |

Two of the three unguarded consumers failed in production. **Enumerate
the consumers of anything whose shape you change — mechanically, by
grepping the symbol, not by recalling the architecture — and guard each
or state in writing why it needs none.**

---

## FU-50 — `hetzner_brain_cron.sh` claims a checkpoint is active when it is not (open)

**Filed 2026-10-21, found by the first post-#571 cron run.**

The 03:30 UTC run of 2026-10-21 correctly registered `id=85` with
`is_active=False` (gate outcome `bootstrap_blocked`, active count still
0), and then logged:

```
[2026-10-21T03:30:19Z] ▶ restarting backend to load id=85
[2026-10-21T03:30:30Z] ✓ backend restarted — id=85 active on next prediction
```

**`id=85` is not active.** The restart/announce block runs
unconditionally on a successful registration rather than branching on
whether the gate actually activated anything. A future reader grepping
the cron log would conclude the checkpoint is live; `rl_checkpoints`
says otherwise, and `rl_checkpoints` is right.

This is the log-line form of the pattern recorded as instance 9 in
`docs/superpowers/decisions/2026-09-08-checks-that-cannot-fail.md` —
a statement about behaviour that was true when written and is now
false. It is cosmetic in the sense that nothing downstream reads it, and
load-bearing in the sense that humans do.

**Fix:** make the restart and its message conditional on the registration
result's `is_active` / `gate_outcome`. When nothing was activated, say
so — and skip the restart, which is pointless work (`docker compose
restart` keeps the same container, so log retention is unaffected, but
it is still ~11s of avoidable churn every night).


---

## FU-51 — the embedded-script escaping stack has cost three incidents (open)

**Filed 2026-10-21. Structural fix, not urgent. Filed so the fourth
occurrence is a decision rather than a surprise.**

Three separate incidents, one hazard: a script embedded in a shell
heredoc inside a YAML `run:` block, piped over `ssh`. Every layer in
that stack re-interprets backslashes, and the failure is silent because
the mangled form is still syntactically valid.

| # | incident | what the escaping did |
|---|---|---|
| #577 | `btc-trend-filter-test` dead on arrival | a line continuation became a literal `\n`, so the next token was passed as an argument |
| #578 | #577's own fix did not fix it | the stray `\n` survived mid-line; `ssh` received five args and ran `n` as the remote command (`bash: line 1: n: command not found`) |
| today | a verification assertion inverted | a heredoc collapsed `"\\n"` into a real newline, so `assert "\n" not in body` tested for **newlines** and fired on every multi-line input -- asserting the opposite of its stated intent |

| **4** | **the commit filing this entry** | an edit anchored on `"\\nfetching"` matched **zero** times: the heredoc collapsed it to a real newline, so the anchor no longer existed in the file. Caught only because the script asserts its match count. |

The third is the worst, because it was a check written *specifically* to
catch the first two and the escaping defeated the check itself. **The
fourth happened while writing this entry**, which is as direct a
demonstration as the argument could ask for: the hazard fired inside the
commit that documents the hazard.

What saved the fourth one was not care -- it was `assert s.count(old) == 1`
before every edit. **An anchored edit that does not assert its match count
fails silently and leaves the file unchanged while reporting success.**
That assertion is the cheap control; `chr(92)` is the per-instance fix;
file-backed scripts are the structural one.

**`chr(92)` is the correct per-instance fix** and is what the current
probes use. But three occurrences of one hazard argues for **removing
the layer rather than disciplining around it** -- requiring everyone to
remember `chr(92)` at exactly the moment they are tired is not a
control.

**THE STRUCTURAL FIX: write the script to a file and execute the file.**

Instead of base64-embedding a script in the workflow and piping it
through `ssh` into `python3 -`, commit the script under
`backend/scripts/` and have the probe run
`docker compose exec -T backend python /app/scripts/<name>.py`. That is
already how `mfe-mae-curve`, `phase-a-scan` and the other file-backed
probes work, and **none of them has ever had an escaping incident** --
the three above are all from the embedded-heredoc pattern.

What it deletes: the shell-inside-YAML-inside-ssh escaping stack, in its
entirety. What it costs: the script must exist in the deployed image, so
a probe can no longer be run from an arbitrary ref without a deploy --
which is exactly the property the embedded pattern was chosen for
(`gate-counterfactual`'s comment says so explicitly: "no new file needed
in the container -- works from any ref").

**So the trade is real and should be made deliberately**: run-from-any-ref
convenience against an escaping stack with a 3-incident history. The
recommendation is to take the file-backed form for anything that will be
re-run, and keep the embedded form only for genuine one-shots where the
code will never be touched again.

## FU-52 — the local test gate was a subset of the real gate (closed, noted)

**Filed 2026-10-21.** CI rejected #591 on `ruff F541` (an f-string with
no placeholders) after a local run that had passed. The cause: **I ran
`pytest` but not `ruff`, and the repo lints in CI** -- so the local gate
was a strict subset of the real gate, and a green local run carried less
information than it appeared to.

**This is the same shape as a check that cannot fail**
(`docs/superpowers/decisions/2026-09-08-checks-that-cannot-fail.md`): a
gate that cannot reject what the real gate rejects is not that gate. The
fix is to run `ruff check .` alongside `pytest` locally; the reason it
sticks is that "my local gate must be a superset of CI's, not a subset"
generalises to any pre-flight check, not just this one.

## FU-53 — bar-fetching defaults to SPOT klines, and futures-only symbols break wherever that default is used (open, THIRD instance)

**Filed 2026-10-22. Three incidents is where per-instance care stops
being the answer.**

The codebase has no single bar-fetch entry point. Each caller reaches for
Binance klines on its own, and **every one of them defaults to the SPOT
endpoint** (`https://api.binance.com/api/v3/klines`). The live fleet has
been futures-first since Phase 4, so any symbol without a spot listing
returns **400 Bad Request** — silently, per-symbol, mid-loop.

**The three instances:**

1. **`run_live_prediction`'s seed (#539)** — seeded from spot, so the
   entire futures-only cohort was **100% dead** until the 2026-09-01
   fix.
2. **`app.ml.validator`'s fetch** — same default, same class.
3. **`a0_escalation`'s helper (2026-10-22)** — reused
   `mfe_mae_curve._fetch_bars_at_tf`, which is spot-only. **60 of 279
   symbols 400'd**, resolving 37,682 of 44,525 rows (84.6%).

**The dropped cohort is systematically `futures_poll`**, which is the
whole point: this is not random attrition. The newest, thinnest,
most-recently-listed symbols are exactly the ones with no spot pair, so
every measurement built on a spot fetch silently excludes them.

**Consequence for already-reported work:** the A0 full-range escalation
result (`2026-10-22-a0-escalation-result.md`) is measured on the
**spot-listed subset**, 217 of 279 symbols. It is not wrong, but its
population is narrower than its pre-registration stated, and
`futures_poll` is **unmeasured** in it — and would be unmeasured in any
future result built the same way.

### The structural fix

**ONE shared fetch helper that selects the endpoint by cohort**, plus
**a guard asserting that no bar-fetching path reaches spot klines for a
futures-only symbol.**

Same shape as the two consolidations this project has already made:

- **`HISTORY_BARS`** — the same constant re-derived per call site until
  the divergence became a defect.
- **the probe migration (#600)** — 19 embedded scripts collapsed to
  committed files once the escaping stack had cost three incidents.

In both cases the trigger was the third occurrence, and in both the fix
was consolidation plus a structural guard rather than more care at each
site. The guard matters as much as the helper: a shared helper that
callers can still bypass is a convention, and this codebase has
demonstrated three times that conventions do not hold here.

**Not built. Filed with its scope**, because the next measurement to
reuse a spot fetch will lose the same cohort without anyone noticing,
and because the cohort it loses is the one the fleet expansion was for.

## FU-54 — Layer 2's lookups miss silently, because each side spells its keys differently (open, after the 15m trial)

**Filed 2026-12-11.** Three key mismatches and one job that was never wired:

| # | what reads | what it finds | result |
|---|---|---|---|
| 1 | `_extract_patterns` read `layer_scores["L2"]` | the key is `"2"` | always empty (fixed, #507) |
| 2 | `signal_id` joined to `inputs_hash` | unrelated ids | zero matches, ever (fixed, #507) |
| 3 | live looks up `BTC/USDT` in `pattern_stats` | rows are `BTCUSDT` | **0 of 51 live pairs match (open)** |
| - | `update_pattern_stats` | had no caller | never ran (fixed, #507). Wiring, not a key |

All four looked healthy for the same reason: **a miss returns a neutral
default** (`[]`, or accuracy 0.5) and nothing counts it. Normalising one
more key fixes one instance; counting misses fixes the class.

**So the live lane has used flat 0.5 weights for its whole life.** Measured
2026-12-11: 182 symbols in `pattern_stats`, none with a slash; 219,395 rows
in `predictions`, all with one. Fitted weights have only ever reached the
shadow worker.

**Do not fix the spelling in passing.** 24 of 51 pairs have warm 15m rows,
so it would switch outcome-fitted weights on in live dispatch. It is a
dispatch-path change. Not before the trial ends.

## FU-55 — the host watchdog messages twice, then goes silent for as long as the fault lasts (open, after the 15m trial)

**Filed 2026-12-11.** `scripts/watchdog.sh` messages when an alert is new and
once more after four ticks (1h). After that there is no repeat at any
interval. Two things make it worse:

- **Getting worse does not re-alert.** The key is the alert's first word, so
  96% and 98% are the same alert. Only the step from "docker disk" to
  "DOCKER DISK" (above 95%) counts as new.
- **The daily all-clear stops too**, because it needs zero alerts.

The disk was above 80% from 2026-11-13 to 2026-12-11, about 2,470 silent
ticks. The last two messages were 2026-12-10 17:30Z and 18:30Z; it was 98%
when found 13 hours later, by hand. This is not the healer's 6h repeat rule.

Third "detected and not said", after C3's capacity model and C3's
warning-severity gap. Above 95% each tick also trims backups to 7 days.

## FU-56 — container logs are unrotated and shipped nowhere (open, after the 15m trial)

**Filed 2026-12-11.** Both stacks run `json-file` with no limits. Staging logs
DEBUG websocket frames and reached 114 GB. Production writes about 27 MB a
day. Promtail ships `/var/log/*.log` only, so a container's log is gone when
the container is recreated.

Fix: per-service `logging:` options (`max-size`, `max-file`) and staging's log
level. Never the daemon config: that needs a Docker restart, and live-restore
is off.

## FU-57 — the MTF connection pool wedges until the process restarts (open, after the 15m trial)

**Filed 2026-12-11.** Every multi-timeframe fetch returns PoolTimeout for hours
or days and recovers only on a restart. The gate fails OPEN: 221 of 1,025
cards sent 2026-11-10 to 2026-12-11 had no MTF read.

- Fixed by #631. #629 ships after that fix's first clean night: the brain
  cron's mistaken restart looked like a backstop but did not run on 6, 8, 9 or
  10 December, and one outage lasted 66 hours.
- A partial failure is silent in the OTHER direction: a failed timeframe votes
  0, which lowers agreement and blocks the card. BNB read 1 of 6 timeframes at
  2026-12-11 07:00Z.
- **Lead, not established:** the event loop stalls 7 to 17s at each close while
  every pair is scored. PoolTimeouts land inside that stall, and at 08:00Z 29 of
  39 sockets dropped with a ping timeout just after it. No bar was lost.
- The startup pre-warm fetches nothing: it runs before the market listings
  load, and logs 180 `UnresolvedMarket` per start (30 symbols x 6). It skips no
  symbol.

## FU-58 — the MTF client opens a new connection for nearly every request (open, after the 15m trial)

**Filed 2026-12-11.** A burst of 282 requests opened 272 connections under the
20-request cap, and 282 without it. `_SHARED_POOL_MAX_KEEPALIVE` is 10 and the
pool holds 20. httpcore 1.0.9 compares that 10 with every open connection, not
just the idle ones, so each connection is closed as soon as it finishes. With
keepalive at 20 the same burst opened 20.

It does not leak, but every candle close pays for about 280 fresh TLS
handshakes. Those may be where the `ConnectTimeout` bursts come from; that is
not established.

It may also be part of why the original wedge was so severe: a pool that never
reuses a connection is a counter, not a pool. It is also why the laptop running
the load test ran out of ports.

## RESTING — is the MTF gate worth its 2.5 cards a day? (the operator decides, later)

**Filed 2026-12-11.** Over 31 days the gate cost about 2.5 cards a day for no
detectable quality gain, with the point estimate weakly in its favour: blocked
cards did 0.16R worse, SE 0.16. Not proof that it earns them. It does not
reopen the decision in #631 to withhold a card with an unread timeframe.
