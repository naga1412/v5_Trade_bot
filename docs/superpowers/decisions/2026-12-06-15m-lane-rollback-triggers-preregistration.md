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
