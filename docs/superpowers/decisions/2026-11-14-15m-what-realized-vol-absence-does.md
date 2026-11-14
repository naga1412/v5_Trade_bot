# Step 2 — what `realized_vol_20d`'s absence does to 15m scoring

Traced through code, not inferred. Every claim below names the line.

## The short answer

**Nothing, to the gate.** `realized_vol_20d` feeds exactly one derived
value, `effective_score`, and `effective_score` is a **persisted column
that never reaches dispatch**. The entry-quality gate compares
`final_score`. So a 15m `final_score` and a 1h `final_score` are the
**same quantity**, and the score bar means the same thing on both lanes.

But a different input *does* reach the gate at 15m, and it is the one
the project already knows is contaminated. That is the finding worth
carrying into Step 3.

## The trace

**1. Where `realized_vol_20d` is computed, and why it is None on 15m.**
`predictor.py:408`: `if is_timeframe_supported(timeframe): realized_vol =
compute_realized_vol_20d(_bar_list)`. `vol_normalization.py:65-72`:
`is_timeframe_supported` returns False for sub-hourly timeframes because
20 calendar days of 15m bars is 1,920 and the buffer holds 504 — the
comment at `predictor.py:402-407` records that before 2026-09-08 it was
computed anyway and returned None on 100% of 15m trades, silently. Now it
is skipped explicitly. **This is the only timeframe-conditional
computation in `predictor.py`** (`grep timeframe` finds no other branch).

**2. What consumes it.** `predictor.py:410`: `effective =
compute_effective_score(final.score, realized_vol)`.
`vol_normalization.py:165-166`: `if realized_vol_20d is None: return
None`. So `effective_score` is **None on every 15m prediction**, by
construction, and is persisted as such (`live_prediction.py:326`,
`shadow/worker.py:1086`, `persistence.py`).

**3. What the gate compares.** `live_prediction.py:507` builds the
proposal with `"pred_score": pred.final.score` — the **raw aggregate**,
not `effective`. `glue.py:278` maps that to `entry_score`.
`entry_quality.py:287`: `effective_score = float(entry_score)` — a
**local variable** that merely borrows the name; it is initialised from
the raw score and then has the L2 boost applied. The persisted
vol-normalised column is read **nowhere** in `app/trading`,
`app/core/gates` or `live_prediction.py` (grep confirms: every hit is
that local or its log string).

So: `final_score` → gate. `effective_score` (vol-normalised) → the
database and the UI, and nothing else. **No normalisation, no default,
no abstention is triggered by its absence.** The 1h figures for the bar
are transferable *on this axis*.

## What IS different at 15m, and reaches the gate

**The L2 pattern boost.** `entry_quality.py:288-301`: when
`PATTERN_BOOST_ENABLED` — **confirmed on, off the running object's own
decision strings**: `base=0.209 + L2_boost=0.10` at 2026-11-14 14:00Z,
and 19,056 of 29,375 entry-quality decisions in 30d carry a boost or
penalty — the gate adds +0.10 when L2 agrees with the signal direction
(`_layer2_agrees_with_signal`, reading `signal.layer2_direction` and
`signal.layer2_confidence`) and subtracts 0.15 when it opposes.

L2's `pattern_stats` is the object `fitted_object_sort_audit` flags:
**live on 15m only, threshold 50, since 2026-09-08**, inert at 100,000
elsewhere. On 1h the boost is driven by a flat prior. On 15m it is
driven by pattern accuracies fitted to realised outcomes.

**So at 15m the gate's effective compare is `final_score ± 0.10/0.15`
where the ± is decided by an outcome-fitted term.** This is not the
vol-normalisation gap the work order asked about — it is a different
input, and it matters more, because it is the one that actually moves
the gate.

### How Step 3's output must be read

A simulated dispatch count at threshold T on 15m is a count of
`final_score ± L2` crossings. The L2 half of that is post-09-08
contaminated. Two consequences, stated now:

1. The simulation should report volume **without** the boost (pure
   `|final_score| ≥ T`) as the primary number, and **with** the boost as
   a secondary, so the reader can see how much of the volume the fitted
   term is manufacturing or suppressing.
2. A 15m volume figure is therefore **not** a measurement of the score
   alone. It is a measurement of score-plus-fitted-L2, and no 1h volume
   figure is a clean comparator for it.

## Other inputs absent or degraded at 15m

| input | status at 15m | reaches dispatch? |
|---|---|---|
| `realized_vol_20d` / `effective_score` | **absent** (None by construction) | **no** — persisted only |
| L2 `pattern_stats` boost | **present and fitted-to-outcomes** since 09-08 | **yes** — moves the gate by ±0.10/0.15 |
| mtf (`mtf_agreement`, `mtf_directions`) | computed independently of the signal's own timeframe (votes on 5m…1w); **unchanged** | yes, same gate |
| `MTF_MIN_AGREEMENT_1H` | name says 1h; **applies to every lane** (`dispatcher.py:280`, no timeframe check); value 3 on the running object | yes — misleading name, not a defect |
| movement band on the card | **omitted** — `movement_band.py:147` returns None for `timeframe != "1h"`, by design (band was measured on 1h ATR) | render only |
| live cooldown gate | enabled, keyed on user × symbol live-trade close; **0 fires in 30d** | in path, inert in telegram-approve |

## Verdict for the work order

- **Does `realized_vol_20d`'s absence change how `final_score` is
  computed?** No. It changes a downstream persisted column only.
- **Are 15m scores a differently-normalised quantity?** No — the gate
  sees `final_score` on both lanes.
- **Is a 1h figure transferable?** On the score axis, yes. On the
  **gate** axis, **no**, because the gate at 15m includes an
  outcome-fitted L2 term the 1h gate does not meaningfully have. Step 3
  reports with and without it.
