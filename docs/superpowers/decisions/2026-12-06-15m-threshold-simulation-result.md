# Step 3: the 15m threshold simulation. Neither calibration passed.

# Correction, 2026-12-10, before the flip

The original text below is unedited. Three things in it are superseded.

**1. The simulator never modelled the regime gate.** The document blames
calibration B's overshoot on silent returns ahead of the dispatcher. That
is about a third of it. The regime gate turned `bear` on 2026-11-25 and has
blocked nearly every LONG since, and the mismatch checklist never named it.

| calibration B, 30 days to 2026-12-10T19:56Z | sent, sim / observed | reach, sim / observed | within 10% |
|---|---|---|---|
| as written | 1.236 | 1.190 | no |
| with the regime gate, read from production's log | 1.106 | 1.073 | no |
| and only the bars that became a decision | **1.022** | **1.001** | yes |

This is post hoc: the 10% was set before, but the two corrections were
found after B failed. It says the gates are now fully accounted for at 1h.
It is not a prediction of 15m.

**2. "None can be built from the data we have" is wrong.** Public klines
replayed bar by bar give a 15m figure that passes its calibration:
`2026-12-10-15m-bar-by-bar-replay-result.md`.

**3. "0.44 keeps 53% of 0.36's volume" is a 1h figure and was read across
to 15m.** It does not carry. At 15m there are four times the bars, and 0.44
is expected to send **more** than 1h does now at 0.36, not half.

---

**As-of 2026-12-06T09:24Z.** Probe `simulate-15m-dispatch`, run
`47632922535`, script `backend/scripts/simulate_15m_dispatch.py` at
`1743897`. The first run (`47631840448`, at `fcc6f6f`) had calibration A
only; its figures are identical to the ones below.

## Verdict

**No validated 15m dispatch-volume figure exists, and none can be built
from the data we have.** The simulator was tested on the 1h lane, where
the answer is known, in two ways. Both failed their criteria:

| 1h, 30d, T = 0.36 | input stream | sent/day | reaching dedup/day | dedup supp. | symbols sent | criterion | verdict |
|---|---|---|---|---|---|---|---|
| **observed** (`dispatch_decisions`) | | **34.13** | **99.33** | **65.6%** | **98** | | |
| A: shadow replay | `shadow_trades`, 351 rows | 7.60 | 7.90 | 3.8% | 42 | inside L2 bracket [0.10, 9.77] | **FAIL**, ratio 0.223 |
| B: per-bar replay, L2 exact | `predictions`, 30,666 directional rows | 40.57 | 114.30 | 64.5% | 126 | ±10% on sent AND on reach, **set before the run** | **FAIL**: sent 1.188, reach 1.151 |

The B tolerance was set in `PERBAR_TOLERANCE` and in the commit message
of `1743897` before the probe ran. It is not revised here.

The 15m lane has no per-bar stream at all. `predictions` holds zero 15m
rows, because the live lane has only ever run at 1h. So B, the better of
the two methods, cannot even be pointed at 15m.

## What the two calibrations do establish

**1. Most of A's 4.5× gap is the input stream, not the replay.** With
the same gates and the same dedup logic, the per-bar stream gets within
19% of observed where the shadow stream was off by 4.5×. B also
reproduces the dedup suppression rate (64.5% against 65.6%), which A
missed completely (3.8%). The shadow stream records one entry per hold.
Production evaluates every bar, and dedup is what absorbs a sustained
crossing.

**2. B's overshoot comes from BEFORE the gates.** That is a hypothesis
that fits the counts; the per-symbol cause has not been measured.

- 30,666 directional predictions, but only 28,674 decision rows in the
  same window. **1,992 (6.5%) never became a decision at all.**
- B sends on 126 symbols, and production sent on 98.
- [`live_prediction.py:428-459`](../../../backend/app/ws/live_prediction.py)
  has two silent returns ahead of the dispatcher. One fires when the
  trade setup is missing. The other is the dispatch-time liquidity
  re-check for every non-`established_top20` symbol: it returns, with
  no decision row, on a failed check *or* on an exception. Both depend
  on live state that `predictions` does not record, so no replay can
  model them.

The overshoot points the safe way for a flood question: real sends come
out *below* what B computes.

**3. Volume falls more slowly with the bar than the shadow stream
showed. This withdraws the range in the draft of this document.** At
each T, 1h, sent/day as a fraction of sent at T = 0.36:

| stream | 0.30 | 0.33 | 0.36 | 0.40 | 0.44 |
|---|---|---|---|---|---|
| per-bar 1h, L2 exact | 1.44 | 1.19 | 1.00 | **0.76** | **0.53** |
| per-bar 1h, pure score | 1.75 | 1.32 | 1.00 | 0.54 | 0.23 |
| shadow 1h, pure score | 1.29 | 1.13 | 1.00 | 0.40 | 0.13 |
| shadow 15m 30d, pure score | 1.22 | 1.09 | 1.00 | 0.45 | 0.15 |
| shadow 15m 90d, pure score | 1.83 | 1.36 | 1.00 | 0.41 | 0.14 |

The draft recommended 0.40 by assuming it keeps about 45% of 0.36's
volume, which is the 15m *shadow* shape. On the only per-bar stream we
have, with L2 applied the way the gate applies it, 0.40 keeps **76%**.
Dedup counts episodes, not bars, and the +0.10 L2 boost carries
raw 0.30–0.36 scores over a raised bar. Both flatten the curve. The
draft's "0.40 → 15–31/day" leaned on the steeper shape and is withdrawn.

On 15m, L2 is the outcome-fitted object, live at threshold 50 since
2026-09-08. How often it boosts on 15m is unknown, so 15m could sit
anywhere between the L2-exact and pure-score rows.

## The unvalidated 15m sweep, for the record (not estimates)

| T | 30d sent/day | 90d sent/day |
|---|---|---|
| 0.30 | 22.87 | 28.91 |
| 0.33 | 20.43 | 21.41 |
| 0.36 | 18.80 | 15.77 |
| 0.40 | 8.37 | 6.42 |
| 0.44 | 2.90 | 2.13 |

These are 15m `shadow_trades`: 1,073 rows over 81 symbols (30d) and
4,007 rows over 121 symbols (90d), zero excluded. Replayed through the
same gates as calibration A, they belong to the class that undercounted
the 1h lane 4.5×. They are **not** dispatch-volume predictions.

## Recommendation: the operator applies this; I do not set it

**Start the 15m lane at `MIN_ENTRY_SCORE_LONG = MIN_ENTRY_SCORE_SHORT =
0.44`.** Set it in the same `docker compose up -d` as the timeframe flip.
Then let real 15m data set the final bar.

Why 0.44, given that the level is unmeasured:

- **The decision is asymmetric.** A bar that is too high costs one day
  of thin volume. A bar that is too low floods someone who verifies every
  card by hand, trips the step-5 trigger (> 40/day) and forces a revert.
- **0.44 is the top of the swept grid.** On the per-bar shape it keeps
  53% of 0.36's volume with L2 boosting as it does on 1h, and 23% with
  pure score. At 1h that is about 21.5/day in B, or about 18/day after
  B's measured 1.19 overshoot.
- **It is not guaranteed to stay under 40.** If 15m produces more than
  roughly 2.2× the 1h volume per bar, 0.44 trips the trigger too.
  Nothing measured rules that out. The step-5 trigger is the backstop,
  not this number.

**The first 24h at 0.44 are the calibration this document could not
do.** Once the live fleet runs at 15m, it writes 15m `predictions` rows.
I expect that from the code path; step 6a reads it back. Then the
per-bar replay (B) can run on real 15m bars and be checked against real
15m sends at 0.44 on the same lane. A same-lane check is the first one
that can validate a 15m number. The bar that targets ~25/day is read off
that, and it is the step-6c recommendation.

The bars are shared because there is one live lane at a time. **If the
lane reverts to 1h, the bars revert to 0.36 in the same command.** That
goes into the step-5 rollback text.

## Found on the way: dedup carries over across the flip

The dedup gate keys on `(symbol, direction)` only, with no timeframe
([`telegram_dedup_gate.py:68-69`](../../../backend/app/trading/execution/telegram_dedup_gate.py)).
So every 1h card sent in the 12h before the flip suppresses a 15m card
for the same symbol and direction until 12h after that send. **For the
first ~12h after the flip, 15m volume is held down by 1h history.** A
"first 24h" count therefore understates the steady rate. Step 5's
trigger needs a read window that accounts for this, and that window will
be stated in the pre-registration before the flip, not chosen after.

Dedup itself stays at 12h for this deploy, as instructed. The 15m
suppression rate cannot come from this simulation. It is a step-6c read
from `dispatch_decisions`.
