# 15m lane rollback triggers: pre-registration (step 5)

**Status:** pre-registration. Committed before the flip and before any 15m
dispatch data exists. Not revised after the flip.

**σ-provenance:** none. No σ, SE or significance test enters any trigger
below. Each trigger is a count compared with a threshold the operator set
(40 cards/day), or a structural fact of the lane (bar closes at
:15/:30/:45). The 1h latency figures are a reference baseline, not a bar:
bar close to decision row, 1,018 `sent_telegram` decisions, 1h, 30 days
to 2026-11-14.

## What the operator applies (I recommend; I do not set)

In `/opt/trading-radar/.env`, then `docker compose up -d` (**never
`restart`**, which keeps the container's old environment):

```
LIVE_LANE_TIMEFRAME=15m
MIN_ENTRY_SCORE_LONG=0.44
MIN_ENTRY_SCORE_SHORT=0.44
```

The bar comes from the step-3 result
(`2026-12-06-15m-threshold-simulation-result.md`). It is a risk-based start,
not a simulated estimate, and the first 24h of real 15m data set the
final bar.

**Revert** uses the same command with `LIVE_LANE_TIMEFRAME=1h` (or the
line removed) and **both bars back to 0.36**. The bars are shared,
because one lane runs at a time, so reverting the lane without them
would leave 1h at 0.44.

## The instrument

Probe `lane-readback` (`backend/scripts/lane_readback.py`, read-only).
The flip time is **read from the data**: the first 15m `predictions` row.
The live lane wrote none before the flip, verified 2026-11-14 and
2026-12-06. The probe queries tables directly and calls no cohort
resolver, so a cold cache cannot change what it reads.

**Read schedule, after the flip:** T+30 min, T+6h, T+12h, T+24h. Each read
reports every aggregate next to its outcome breakdown and its excluded
count.

## Trigger 1: volume, leading to RECOMMEND REVERT

Count 15m `sent_telegram` rows in `dispatch_decisions` from the flip
onward.

- **Window A**: sends in `[flip, flip+24h)`. Fires when **A > 40**.
- **Window B**: sends in `[flip+12h, flip+24h)`, doubled. Fires when
  **2·B > 40**, that is at the 21st send in those 12 hours.

**Why there is a window B.** The dedup gate keys on `(symbol,
direction)` with no timeframe. So 1h cards sent in the 12 hours before
the flip suppress 15m cards for up to 12 hours after it. Window A alone
would undercount the steady rate during exactly the hours it covers.

Both windows fire **the moment they are crossed**. Neither waits for 24h
to finish, because a manual verifier is flooded in real time. Exactly
40 does not fire; 41 does.

**Not a trigger:** volume well **under** ~25/day at T+24h. That leads to
the step-6c read instead: run the per-bar replay on real 15m predictions,
calibrate it against real 15m sends at 0.44 on the same lane, and
recommend a lower bar.

## Trigger 2: healer, leading to RECOMMEND IMMEDIATE REVERT

**Silence counts as firing.** Trigger 2 fires on any of:

1. The `healer_detector_task` heartbeat is older than 600 s (two 300 s
   ticks), or its status is not `ok`.
2. C3's own lane timeframe, run in the container, is not `15m`.
3. C3's expected-pair set contains any pair that is not `15m`, or is
   empty.
4. C3's expected-pair set does not equal an independent count: the
   latest `live_fleet_universe` snapshot plus the BTC/USDT singleton, at
   15m. This is the capacity check. "20 × 1h = 20 pairs" was the defect.
5. Any C3 `critical` finding after the flip. That means the 15m fleet is
   not producing, which C3 escalates as a universe stall. This item is
   **my addition** to the operator's list, and it is labelled as such.
6. **The probe cannot complete section [4].** A failed read is not a
   pass.

## Trigger 3: the flip did not take, leading to READ THE RUNNING OBJECT (not revert)

Trigger 3 fires on any of, from T+30 min:

1. No 15m `predictions` rows exist at all.
2. Any of the four lane reads is not `15m`:
   - `Settings.LIVE_LANE_TIMEFRAME` in the container
   - `ws_keepalive_task` heartbeat `details.timeframe`
   - `futures_poll_task` heartbeat `details.timeframe`
   - the newest `BTC/USDT` predictions row, which is the singleton. It
     has no supervisor heartbeat; every `run_live_prediction` instance
     shares `live_worker`.
3. Any `1h` predictions row with a bar open more than 1h after the flip,
   meaning some worker is still on 1h.
4. Once at least 8 sends exist: fewer than **50%** of 15m sends come from
   bars closing at :15/:30/:45. A 1h lane puts 0% there; uniform 15m
   firing puts about 75% there.

Response: `settings-check`, `docker compose config | grep LIVE_LANE`,
then `up -d` again. A wrong variable **name** cannot be caught any other
way: `config.py` has `extra="ignore"`, so a misspelled name silently
takes the default.

## Latency (step 6b): reported, and a trigger only for investigation

The probe reports bar close to decision row for 15m sends, median and
p90, against the 1h baseline of **23.78 s / 54.33 s** for the same stage.
The per-bar work is unchanged, so this should not move. A **median above
60 s** means the 4× bar rate is costing something. That is investigated;
it is not a revert.

**The "up to 45 minutes earlier" claim is structural, not measured.** A
setup waits for the bar to close: 7.5 min on average (at most 15) at 15m,
against 30 (at most 60) at 1h. No table records when a setup *became*
true, so the probe cannot measure setup-to-card time directly. It checks
the structure instead: the off-:00 share in trigger 3, plus the latency
above, which bounds the pipeline's contribution.

---

# Amendment A, 2026-12-06: before the flip

Written after #625 merged and **before the flip**, under the operator's
instruction that the flip is held until steps 1 and 2 are reported. No 15m
dispatch data exists yet. Nothing above is edited; where this amendment
supersedes an item, it says so.

## A1. Why the start bar is 0.44, recorded as the operator reasoned it

- **"Change one variable" was never available.** Moving the lane from 1h to
  15m already breaks the baseline. Holding the bar at 0.36 would not make
  the flip a one-variable change.
- **The risk is asymmetric.** Flooding a manual verifier is the real
  failure, and it happens in real time. Sending too few cards is
  recoverable.
- **Starting high makes the second move clean.** The next change is then a
  threshold move on a lane that is already running at 15m: one variable.
- **0.44 is a volume brake on the evidence, not a quality filter.**
  - Step 1 (`2026-11-14-15m-band-flatness-result.md`): the bands are FLAT at
    the pre-registered 0.36 boundary in the clean pre-2026-09-08 window, and
    the result replicated in both halves.
  - The region at or above 0.44 holds about 150 trades in that window. Its
    3σ minimum detectable effect is about 11 percentage points of win rate,
    so a quality effect confined above 0.44 cannot be excluded. None is
    claimed.
  - The raise is **not** described as improving signal quality anywhere.
- **Same scale (step 2, `2026-11-14-15m-what-realized-vol-absence-does.md`).**
  The gate compares `final_score`. `realized_vol_20d` feeds only
  `effective_score`, which never reaches dispatch. So 0.44 and 0.36 are on
  the same score scale. What differs at 15m is the gate axis: the L2
  pattern boost is outcome-fitted on 15m (threshold 50, live since
  2026-09-08) and inert on 1h.
- **Reporting rule.** A rate observed at 0.44 is reported as "15m at 0.44".
  It is never reported as "15m runs at X/day". The 1h figures (28.10 /
  28.19) are not cited as support for anything at 15m.

## A2. The dedup mirror: a revert carries over too

The gate keys on `(symbol, direction)` with **no timeframe**
(`telegram_dedup_gate.py`). So the carry-over runs in **both** directions:

- **Flip (1h to 15m).** 1h cards sent in the 12h before the flip suppress
  15m cards on the same `(symbol, direction)` for up to 12h after it.
- **Revert (15m to 1h).** 15m cards sent in the 12h before the revert
  suppress 1h cards for up to 12h after it.

**A quiet 1h stream for up to 12h after a revert is the mirror. It is NOT
the revert failing.** The revert is read from the lane reads and from 1h
`predictions` **rows**, never from sends. The probe now detects a revert:

- **State REVERTED:** 15m runs exist, the latest has stopped, and every
  running read is 1h.
- **What it prints:** the count of 15m cards sent in the 12h before the
  revert (the suppressors), 1h rows since the revert, and this note.
- **What it does not evaluate:** the 15m triggers, which would misfire on a
  reverted lane.

## A3. The first 12h after ANY flip or revert prove nothing about the bar

- **Hours 0–12 undercount by construction.** That is the carry-over above.
- **T+30 min and T+6h are structural checks only.** They cover the lane
  reads, C3, rows written, BTC exactly once, the latency and the off-:00
  share.
- **Only hours 12–24 are readable for volume.** The probe prints this beside
  every count, as `STRUCTURAL ONLY` before 12h.
- **An undercount can fire trigger 1 early but never clear it.** Window A
  above 40 inside hours 0–12 is a floor, so trigger 1 stands. A quiet
  0–12h says nothing.

## A4. Per-site read-back (supersedes trigger 3 item 2's "four lane reads")

The lane is read at each site from **that site's own source** and printed
per site, never aggregated first:

| site | read from | what it is |
|---|---|---|
| host `.env` | grep on the host | DECLARED |
| container env | `docker inspect .Config.Env` | as CREATED |
| Settings | fresh interpreter in the container | the container's env, NOT the running process |
| keepalive fleet | its own heartbeat, plus its own `starting (tf=…)` and per-child start lines since the container started | running |
| futures_poll fleet | the same, for futures_poll | running |
| BTC singleton | its rows whose bar closed after the change | running (no heartbeat of its own) |
| healer C3 | its own heartbeat, `details.c3` (lane, boot grace, expected count) | running |

- **How `.env` reaches the container.** `.env` reaches the backend through
  compose `env_file:`, not a bind mount. Only `up -d` recreates the
  container with it. If the host `.env` and the container env disagree on
  any lane key, **trigger 3 fires**: the container was not recreated.
- **C3 is read off the running object.** Trigger 2 items 2–4 now read the
  lane and expected count from the running healer's heartbeat. They no
  longer use a fresh interpreter. During C3's boot grace the probe reports
  "in boot grace", which is not a mismatch.
- **BTC exactly once.** This is added to trigger 3 before the flip. It
  passes only if:
  - BTC/USDT has exactly one row per 15m bar-open since the flip.
    `predictions` has no unique key on `(symbol, timeframe, ts)`, so a
    second writer shows up as a second row. The baseline is 0 duplicates
    in 173,308 1h groups over 120 days.
  - **And** neither fleet's own start log shows BTC/USDT.
  - **And** each supervisor's own start line is present. If it is missing,
    the verdict is UNATTESTED, never YES: an incomplete log proves nothing
    by its silence.
- **Excluded or unresolved count beside every aggregate.** keepalive: spot
  cohort minus the excluded singleton, against heartbeat children.
  futures_poll: cohort against children, producing and dead. C3: expected
  against fleet + singleton − overlap. BTC: bars written against bars due.
- **Flip time.** It is now the first bar-open of the **latest** 15m run. A
  gap of more than 1h starts a new run, so a re-flip after a revert is not
  dated at the first flip.

## A5. Healer C3 windows at 15m (the operator's item 4)

**The per-pair window scales.** C3 is stale at 2 bars plus 120 s
(`C3_CLOSE_TO_WRITE_SLACK_SECONDS`): 1,920 s at 15m and 7,320 s at 1h. A
15m pair is flagged within one bar of a missed write, not four.

**The boot grace did not scale, and it was a blocker. It is fixed before
the flip.**

- **Before:** a fixed 3,900 s. At 15m, C3 was blind for 65 minutes, four
  bars, after every container start. The flip **is** a container start.
- **Now:** one lane bar plus 300 s. That is 1,200 s at 15m and 3,900 s at
  1h, unchanged.
- **Effect on the reads:** C3 evaluates from T+20 min. A C3 CRITICAL
  (trigger 2 item 5) can fire from T+25 min, because the streak needs two
  ticks. The T+30 min read sees an evaluated C3.

**The 120 s slack removes a false warning at bar close.**

- `predictions.ts` is the bar open, so an on-time pair's newest row is
  exactly 2 bars old at each close, until the new row lands.
- At 1h, 14 days to 2026-12-06, 16 C3 warnings were exactly this. Every one
  was 57–104 s past threshold.
- At 15m there are four times as many closes.
- The last write per close (7 days, 168 closes) was p50 55 s and p90 78 s.
- 120 s removes all 16 of those warnings and no others.

**A symbol rejoining the fleet is excused** (added 2026-12-10, still
before the flip).

- **The re-read that found it.** In the 96h after #624, C3 warned 29
  times: 11 were the bar-close edge above, and 18 were a symbol that left
  the fleet and came back. None was a symbol that had been running and
  went quiet.
- **Why a rejoin looks stale.** Its newest row is from the earlier stint,
  8 hours to 81 days old in those warnings, until its child spawns.
- **The excuse is narrow.** It needs an earlier snapshot that lacks the
  symbol. It expires with the new-symbol grace. An excused pair is not
  counted in the universe-stall ratio, so it cannot hide a real stall.
- **Net effect:** after this, a C3 warning means a real drop.

---

# Amendment B, 2026-12-10: before the flip

Corrects one bullet of A1. No 15m dispatch data exists yet.

## B1. "Same scale" in A1 was too strong

A1 says 0.44 and 0.36 are on the same score scale. That holds **within
15m**, which is where step 1 measured the bands. It does **not** hold from
1h to 15m: the formula is the same, but a given bar is harder to clear at
15m. Evidence is in the correction at the top of
`2026-11-14-15m-what-realized-vol-absence-does.md`.

Consequence for the reads: fewer cards at 15m than the 1h curve implies is
**expected**. It is not a fault in the flip, and it is not evidence that
0.44 is right.

## B2. A trap that switches on after the T+24h read

`thin_orderbook` cannot fire until about 60 hours after the container
starts, and the flip is a container start. A small drop in volume after
T+60h has this as a candidate cause. Any later container start resets the
clock.

No trigger changes.

---

# Amendment C, 2026-12-10: before the flip

Adds two reads the triggers above did not cover. No 15m dispatch data
exists yet. **Nothing here changes trigger 1, 2 or 3.**

## C1. Sustained C3 staleness: whose fault decides the response

Trigger 2 item 5 already covers a C3 **critical**. That needs every pair
stale on two consecutive ticks. Below that, C3 only warns, and a warning
pages nobody: 57 stale pairs of 58 is a warning. This read covers the gap.

`lane-readback` section [9] counts, from the `predictions` rows, how many
due bars each pair has missed, and sets that beside C3's own count.

| reading | rows | C3 | response |
|---|---|---|---|
| `FLEET` | more than 10% of pairs are 3+ bars behind | any non-zero, or silent | **RECOMMEND REVERT.** The lane cannot keep up, or has stopped |
| `DETECTOR_BLIND` | any pair is 3+ bars behind | says 0 | **RECOMMEND IMMEDIATE REVERT.** The watchdog is not watching, which is the same response as C3 silence |
| `SYMBOLS` | 10% of pairs or fewer are 3+ bars behind | any non-zero, or silent | not a revert: those symbols |
| `UNCONFIRMED` | every pair on time | flags pairs | not a revert: it cleared since C3's tick, or the **detector** is wrong. Re-read |
| `BRIEF` | behind by 1 or 2 bars | any | re-read |

- **3 bars and 10% are my choices, not measured.** 3 bars is 45 minutes at
  15m. 10% of 58 pairs is 6 pairs.
- **Pairs still joining are excluded.** They use C3's own joining grace and
  are counted separately in the output.
- **It is first readable about 62 minutes after the flip**, when 3 bars
  have come due. The T+30 min read will say `TOO_EARLY`. C3 itself
  evaluates from T+20 min, so T+30 min is not blind.
- **Do not count C3 warnings to judge "sustained".** An unchanged stale set
  is re-warned at most once every 6 hours.

Section [9] also prints the last decision row per close against a 1h
baseline of 108 s worst and 83.7 s p99. That baseline is 12,185 rows over
335 closes in 14 days, with 22 catch-up rows excluded.

## C2. The low side

Every trigger above watches the high side. This one watches for too few
cards. **It is qualitative on purpose: no card count is named, because
none would be honest.**

Section [10] reads hours 12-24 after the flip. It counts the distinct
(symbol, direction) that cleared the score bar, and sets it beside the same
count on 1h, in the same clock hours, on each of the 7 days before.

| reading | meaning |
|---|---|
| `BAR` | fewer cleared than the 1h median: **possible scale mismatch. Not regime** |
| `REGIME` / `OTHER_GATE` | as many cleared as on 1h, then a gate stopped them all |
| `NO_DECISIONS` | the lane is not deciding anything |

**Why regime cannot hide a tight bar here.** The regime gate has read
`bear` since 2026-11-25T04:00Z. It blocked 479 of the 499 LONGs that
cleared the bar from then to 2026-12-10T16Z, on a BTC daily signal that is
the same on either timeframe. So a quiet day can come from regime. The
decision log records the score verdict even when the regime gate blocks,
so the two are read apart. `BAR` is asked **first**: if the bar lets two
signals through and the regime gate stops both, the reading is `BAR`.

## C3. The dedup mirror, and the ceiling

The mirror after a revert is already A2. The ceiling follows from the same
key: (symbol, direction) with a 12h cooldown is at most 2 sends a day per
direction, so 58 pairs allow **232 cards a day**. It is not a brake at any
bar under discussion.

## C4. What the replay says the volume will be

`2026-12-10-15m-bar-by-bar-replay-result.md`. At 0.44, 15m is expected to
send about **1.3 times** what 1h sends now at 0.36: roughly 31-42 cards a
day. That is the high side, not the low side. On that estimate **trigger 1
would fire at 38-58% of flip times, with nothing wrong.** Trigger 1 is not
changed here. Whether it or the start bar should change is the operator's
decision before the flip.

## C5. Dating the flip

A `futures_poll` child writes its last **closed** bar the moment it starts.
After the flip that can be a bar from before it, on those pairs only. Dating
the flip there would make BTC read one bar short. The probe now dates the
flip at the first bar that closed after the container started.

---

# Amendment D, 2026-12-11: after the flip

This one is written **after** the flip, on the operator's instruction. It
supersedes trigger 1's threshold. Nothing above is edited.

## D1. Trigger 1 is a share of the same day's 1h count

Trigger 1 no longer fires at 40 cards a day. It fires when, over 24 hours,
both are true:

- live sent **more than 40** 15m cards, and
- that is **more than 1.5 times** what 1h would have sent in the same hours.

"What 1h would have sent" is the 1h replay of the hours live scored each
pair, at 0.36, with the same regime gate and 12h cooldown, times 0.83. Live
sends 0.83 of what that replay says. `backend/scripts/lane_share.py` works
it out.

Above 40 cards `lane_readback` says **UNRESOLVED, not a revert signal**. It
never recommends a revert on volume by itself.

Two further changes:

- The look at 40 cards now also covers the last 24 hours at any time. As
  first written it ended for good 24 hours after the flip.
- The two windows of the flip's first day stay, as a look only.

## D2. Why 40 was wrong

40 was set against a bear market. In the replay of 82 days, 19 September to
9 December, 0.48 passes 40 cards on 31% of days with nothing wrong: 7% in
bear, 26% in bull and **41% in neutral**. The regime gate lifting would have
fired it.

## D3. Where 1.5 comes from

σ-provenance: daily 15m-to-1h ratios over those 82 days, 282 pairs, each
multiplied by every one of the 39 daily live-to-replay ratios seen at 1h
since 24 October. It is a set of observed ratios, not a fitted distribution.

| Fires above | Ordinary days it would fire on |
|---|---|
| 40 cards alone (the old rule) | 31% |
| 40 cards and 1.4 times | 2.4% |
| **40 cards and 1.5 times** | **1.3%** |
| 40 cards and 1.6 times | 0.5% |
| 40 cards and 2.0 times | 0% |

1.5 is the lowest round figure that ordinary days pass less than 2% of the
time. The replay alone gives a typical day of 0.83, weekdays 0.94 and
weekends 0.58. On the 22 days above 40 cards, its highest is 1.38.

**What it can miss.** A fault that adds less than half again to a busy day
does not fire it. Nor does any fault on a day below 40 cards.

## D4. The two contaminated pairs

The operator asked for the distribution with and without the two
contaminated pairs recorded in FU-48, in case they moved the threshold.

They cannot move it. They are two matched shadow trades of 5 September, so
they are before the window, and the replay reads public prices rather than
trade records. FU-48 was later closed with "Measurement impact: NONE".

The check that does bear on it is dropping each of the 229 pairs that sent
anything, one at a time. The pooled ratio stays between 0.809 and 0.819, so
no single pair sets the threshold.
