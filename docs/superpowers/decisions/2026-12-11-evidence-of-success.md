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

## The advisory side: numbers carry preconditions too

> **Before any inference off a reported number, state that number's
> interpretability preconditions and confirm they held.**

This is rule 2 applied to analysis, set by the operator on 13 December. A
reported number is a reading. Its preconditions are the conditions under which
it means what it seems to mean. The code-side instances above are checks that
reported success they had not measured. These are numbers carried past the
population or conditions they were measured on. Six in three days, made by
both sides of the exchange:

| Number | Read as | The precondition it needed | What was true |
|---|---|---|---|
| 96% of 15m cards need the +0.10 L2 bonus to clear 0.48 (11 Dec) | 0.48 is an L2-agreement filter, so L2's agreement rate drives volume | the bonus must be uncommon among the bars that just missed, too | L2 agrees on 94% of all bars scoring 0.38 or more. The bonus is close to a constant, and the score decides |
| About 20 cards a day at 0.48 (10 Dec) | the steady state, with volume stepping down at about 60 hours when `thin_orderbook` comes online | the replay must have run long enough for `thin_orderbook` to fire | the replay held 504 bars and the trap needs 744, so 20 a day is the trap-off figure. The trap's real effect is about −2% (274 to 268 cards). There is no step at 60 hours |
| corr(cards a day, pairs) = −0.16 (11 Dec) | fleet drift cannot move the 21.3 cards a day | measured at 15m, within one regime | a raw 1h correlation over 51 weekdays, not controlled for regime. Fleet drift's effect on 15m volume is unmeasured (#632) |
| dedup suppression 24 of 40 = 60% (12 Dec) | a ratio of 0.71 against the replay's 44%, so about 15 cards a day, and the bar question reopens | count only after hour 12, when 1h cards sent before the flip no longer suppress 15m ones. This was written down before the flip, on 11 December | 14 of the 24 were 1h carry-over. A cooldown holding only 15m cards gives 17 of 40 = 42.5%, against the replay's 44.1%. The revision was retracted on 13 December |
| the liquidity re-check drops "about 16%" (12 Dec) | the share of cards the re-check removes | the denominator must be the population the drops came from | 3 drops ÷ 16 cards sent. Drops over survivors is not a rate. 3 of the 59 bars that cleared 0.48 is 5.1% |
| Telegram message_id 6689 for the live MTF-alarm drill (12 Dec) | F1 closed: the running backend's alarm reaches the operator | delivery must be seen on the phone. A message_id is Telegram's API accepting the message, a server-side send confirmation: the attempt, not the goal state | nobody had checked the phone. F1 is provisionally closed until someone does. #629, whose gate needed F1 closed, shipped on 13 December on this reading |

The dedup row shows how it happens. The precondition had been written in
advance. The probe printed the carry-over line. The rate was still handed over
whole, and the inference was built on that. **Whoever reports a rate splits it
by its stated precondition, or says plainly that it is unsplit.**

The F1 row is the same mistake made with a receipt instead of a rate. The
operator recorded F1 closed on message 6689, and the trial read had reported
"F1 CLOSED" on the same id. Both took the API's acceptance for delivery. A
receipt says Telegram has the message. Only someone looking at the phone can
say the operator got it. Every delivery claim in this project rests on
receipts, including the 879 signal cards of the 30 days to 13 December; none
has been checked against the
phone.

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

**The trial's own instrument misreported the things it exists to report (12
December).** `lane_readback.py` is the probe every 15m trial read runs. Two
faults:

- **It recommended a revert on a regime change.** Over 40 cards a day printed
  "TRIGGER 1 FIRED: volume > 40/day -> RECOMMEND REVERT". A neutral market
  passes 40 on 41% of days with nothing wrong. So if the bear market lifted,
  the instrument would have advised reverting the lane. That is the misreading
  the read order (regime gate first) exists to prevent. It now says "TRIGGER 1
  UNRESOLVED, not a revert signal" until the same day's 1h share is known.
- **It contradicted itself about a fleet refresh.** A fleet snapshot written
  71 seconds after C3 last looked was reported in section [4] as "inside boot
  grace", in the same read whose section [2] showed the process was hours old.
  Main's copy (from #628) does not handle the race at all. A read in that
  window prints MISMATCH and "TRIGGER 2 FIRED ... RECOMMEND IMMEDIATE REVERT".

Both are fixed on #640, which merges after Monday because `backend/scripts`
deploys. Until then, trial reads run from #640's branch, and main's copy of the
probe must not be used for a trial read.
