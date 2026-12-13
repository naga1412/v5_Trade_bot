# Evidence of success

**Status: standing rules, set by the operator on 2026-12-11.**

## Rule 1

> **Evidence of success must measure the goal state, never the attempt and
> never the absence of a complaint.**

"I restarted it" is an attempt. "Nothing alerted" is an absence. Neither says
the thing works. For an alarm this means:

- Only seeing the thing working again clears or lowers it. A restart does not.
- A reading that could not be taken is its own answer. It is not zero, not
  "ok", and not agreement.
- A check that crashed did not find nothing.

## Rule 2

> **A drill or probe must assert its own preconditions obtained before
> interpreting its result.**

The C7 drill on 11 December meant to lose a third of its reads. It also asked
Binance for `AAVE/USDT`, which Binance refuses, so more were lost than it
meant. Every step but the last still passed. Checking that some reads worked
would not have caught it: check that the condition you created is the one you
got.

## How the mistake looks

| Where | What it took as success | What was true |
|---|---|---|
| Watchdog | it restarted the worker | the alarm was lowered to a tier nobody receives |
| Fleet refresh | the run had started | every run could fail, and the error count reset each time |
| Healer C1 to C6 | no findings | the check had crashed |
| Healer C3 | no alarm | read as spare capacity |
| L2 lookup | a score of 50 came back | the lookup missed, and 50 is the default |
| MTF check | no timeframe objected | none had been read |
| Disk watchdog | already alerted | nobody had dealt with it, and the disk reached 98% |
| Watchdog "self-heal succeeded" | the alert stopped appearing | also what an unreadable disk looks like |
| `docker compose restart` | the command succeeded | the new setting was not loaded |
| `docker compose ps` | the uptime was recent | says nothing about which setting is live |
| Exchange sync | four of five exchanges said ok | Bybit has saved nothing since May |
| Adapters page | "Healthy" for all five | no adapter has a health check |
| MTF pre-warm | "completed" | 0 of 30 loaded |
| Liquidation monitor | "buffer healthy" | it compares the entry price with itself |
| Nightly audit-chain check | sent a critical alert | it went to an email address nobody set up; it fired every night from 8 May (1,462 alerts over 218 nights) and every one was false |
| CI on PR #634 | no failing check | no check had run. GitHub kept a stale "conflicting" flag after the branch was updated and moved to main, and it runs no pull-request checks on a PR it thinks conflicts. Main was already in the branch, so nothing conflicted (12 December) |

**The largest single instance is the healer.** C1 to C6 are 6 for 6 on rule 1: a check that crashed reported no findings, and no findings is also what healthy looks like. So every "healthy" reading the healer ever produced was unverified. That does not make them false. It means none of them can be told apart from a crash. #635 makes a crash page.

**The same mistake one layer up: CI.** "No checks reported" on a PR looks like "nothing failed". On 12 December #634 showed exactly that for its new head, because GitHub's mergeability flag was stale and it starts no `pull_request` run on a PR it thinks conflicts. A PR is green only when a run on its **head commit** has finished and passed. A missing run is not a pass. #634 needs one before it merges after Monday.

**The audit-chain alarm could not tell a break from its own blind spot.** The nightly check hashes JSON columns as Postgres returns them, and JSONB reorders keys. So it could never reproduce a row with a JSON column, and it reported a break every night. A real break would have looked the same. On 12 December all 293,661 chained rows were re-derived the way they were written: every row reproduces, from 7 May (brain_decisions from 19 July), with no broken link. That reading has limits. Nothing outside the database anchors the chain, so a full rewrite by someone with database access is not excluded. Unhashed columns (`mtf_agreement`, `p_win`, `symbol_source` and others) are not covered. `prediction_validations` and `dispatch_decisions` are not chained. Intact is not the same as true, so 480 shadow trades (every 22nd id) were also checked against Binance candles. 479 match on entry, exit bar and exit reason. The other one (id 7993, TSLAB/USDT 15m) closed one bar after the first touch.

## Still broken, 11 December 2026

PR #635 fixes the first three rows above and the nightly audit-chain check.
#629 fixes the brain cron. The rest of this list has no fix yet.

**Money:**

- `liquidation_monitor.py`: `get_position` returns Binance's `entryPrice` and
  the monitor uses it as the current price, so the distance to liquidation
  never shrinks. It cannot warn and cannot auto-close. Its tests pass a moved
  "entry price" that Binance would never send. A failed check or auto-close
  (`action="error"`) is also dropped without a log line.
- `test-trade-live-close-all`: the emergency close covers BTC and ETH only, and
  its exit code is `0 if closed >= 0`, so it cannot fail.
- `live_exit_monitor.py`: an error on one position is logged, then the
  heartbeat says ok.
- `evaluate_auto_demote` (audit chain broken: go manual and freeze) has no
  caller. Wiring it up today would freeze trading at once, because four chains
  have been broken since May.
- `telegram_polling.py`: says ok while Telegram refuses it, so a tap on
  Approve may never arrive.

**Workers:** `futures_poll` counts a runner that returned as recovered, and
leaves dead ones out of its coverage count. The keepalives call a task that is
alive a task that is producing. `health_pinger` reports adapters nobody checked.

**Healer:** C2 is silent below 30 predictions. C5 reports a regression once.

**Host (`scripts/watchdog.sh`):**

- An alert is remembered by its first word. Once "backend RestartCount" has
  fired, "backend container missing" is never sent.
- The alert is remembered before it is sent, and nothing checks that it was.
- "Self-heal succeeded" is sent whenever an alert stops appearing.
- An unreadable disk, memory or database reading is silent. The backup check
  looks at the newest file's date, not whether it can be restored.

**Backups:** `backup.sh` sends ✅ with no off-site copy made.

**Records:** `prediction_validations` records the wrong outcome. A row falls due when the target bar opens. The validator then takes the latest bar's close, which is the price seconds after the open, or the price whenever it gets to the row. 104,068 rows in September and October were validated more than 3 bars late. On a 450-row check, 4 target prices matched the real close, and the recorded move had a correlation of −0.015 with the real one. It feeds the dashboard's "Live accuracy" badge and the `direction-performance` probe. It voids the Phase 2.1 brain AGREE/DISAGREE study; the brain conclusion stands on the Phase 2 offline evaluation. None of the shadow, candle or dispatch results rests on it.

## Audit of rule 2, 11 December 2026

The test: could it look clean and exit green when what it assumed was not
true? Of the 97 ops probes, **27 fail**, 39 pass, and 31 print rows without
interpreting them.

| Kind | Probes that fail |
|---|---|
| Trading | `test-trade-live-close-all`, `test-trade-close-all`, `test-trade-open`, `enable-live-telegram-approve`, `disable-live-telegram-approve` |
| Health | `errors`, `health-summary`, `staging-verify`, `ws-probe`, `regime-live-check`, `system-truth`, `check-events`, `audit-replay-verify`, `live-gate-block-audit`, `signal-lookup` |
| Brain | `brain-cron-trigger`, `brain-activate`, `brain-reeval-checkpoints`, `brain-nan-stablecoin-repro`, `brain-nan-warmstart-repro`, `brain-offline-eval` |
| Analysis | `stats`, `shadow-debug`, `stablecoin-hygiene`, `mfe-mae-curve`, `top-decile-anomaly`, `send-test-cohort-cards` |

Healer checks: C7 and C8 pass, C1 to C6 fail until #635 is deployed (C2 still
fails after it). Host watchdog: 6 of 9 fail.

How some of them fail, as a guide to what to look for:

- `disable-live-telegram-approve` prints "Reverted" without reading the running
  backend.
- `health-summary` runs the watchdog in a new process, which cannot know a
  worker's error count.
- `signal-lookup` searches for `TRXUSDT`; the table stores `TRX/USDT`.
- `brain-cron-trigger` looks for a log line that nothing writes.
- `top-decile-anomaly` reports a parse failure as "no data".
