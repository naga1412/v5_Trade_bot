# Step 2 — what `realized_vol_20d`'s absence does to 15m scoring

# Correction, 2026-12-10, before the flip

The original text below is unedited. Two of its claims are **withdrawn**:

- that a 15m and a 1h `final_score` are "the same quantity"
- that a 1h figure is transferable "on the score axis"

Its answer about `realized_vol_20d` itself still stands: no effect on
`final_score`.

## Does 15m compute `final_score` differently?

| question | answer | evidence |
|---|---|---|
| Normalisation | **identical** | `final_score` averages the layers that voted. That was exactly 6 in every trade on both lanes: 2,780 at 15m and 931 at 1h (`shadow_trades` opened since 2026-09-09, Mon-Thu UTC, so the weekend trap is out of the comparison). |
| Defaults | **none triggered** | `effective_score` is None at 15m and nothing in dispatch reads it. |
| Abstention | **identical** | Layers 1-6 vote on both lanes. L7, L8 and L9 abstain on both. |
| Input values | **different, in three places** | below |

> **Update, later on 2026-12-10.** The replay caveat under item 1, "no
> volume figure may be taken from this replay", was about that sampled run.
> The excess above 0.36 came from which bars it sampled: on the same 3,445
> 1h bars, replay and production had 115 and 107 at or above 0.36. A run
> over every bar passed its calibration and does give volume:
> `2026-12-10-15m-bar-by-bar-replay-result.md`.

## The three inputs that differ, largest first

**1. The `price_extreme` trap. It is the one that matters.** It multiplies
the score by 0.85 when a LONG is within 0.5% of the 200-bar high, or a
SHORT within 0.5% of the low. The 0.5% is fixed. At 15m, 200 bars is 50
hours and price moves less per bar, so strong signals sit inside 0.5% far
more often.

- **Production.** Of shadow trades whose score cleared 0.44 *before*
  traps, the share still at or above 0.44 *after* them was **71 of 154
  (46%) at 1h** and **184 of 538 (34%) at 15m**. That is 2.6 sigma, treating trades as independent.
  Both lanes are cut at a final score of 0.30 by shadow's entry bar, so
  this is a comparison between lanes, not a rate for all bars.
- **Replay.** Running the real layer and trap code on 24 symbols over 30
  days, `price_extreme` fired on 2.5% of 1h bars and **10.2%** of 15m
  bars. Among bars at or above 0.36 before traps it was 12.9% against
  **41.0%** (95% by symbol: 4.9-22.3 and 34.6-47.6).
- **How far to trust the replay.** Tolerances were set before it ran.
  Mean trap factor at 1h passed (0.8938 against production's 0.8949,
  limit 0.01). Seven of the eight traps that fire above 1% landed within
  25% of production; `volume_no_followthrough` **missed, at +26%**.
  `price_extreme` itself landed at -6%. The share of bars above 0.36 came
  out too high (3.36% against 2.48%), so **no volume figure may be taken
  from this replay**.

**2. Layer 2's pattern weights.** The original text covered only the gate's
+0.10/-0.15 boost. Layer 2 is also one of the six averaged layers, and at
15m its weights are fitted to outcomes (249 warm rows across 32 symbols,
mean accuracy 0.298 against the flat 0.5 used at 1h). Recomputing 4,102
real 15m trades with flat weights, the fitted ones moved 34% of scores, by
at most 0.021. At 0.44 the net is 12 fewer crossings out of 233. Small.

**3. The `thin_orderbook` trap switches on about 60 hours after a container
start.** It needs 744 bars and the buffer starts at 504. At 1h that takes
10 days of uptime, and it fired 0 times in 39,539 predictions. At 15m it
takes 2.5 days. It hits quiet bars: in the replay, 2 of the 354 strong
ones. Not a volume risk, but it lands after the T+24h read.

## So are 0.44 and 0.36 on the same scale?

- **Within 15m: yes.** Step 1 read 15m scores that already contain all
  three effects, so its FLAT result applies to a 15m bar directly.
- **From 1h to 15m: same formula, not the same difficulty.** A given bar
  is harder to clear at 15m. "Raise the bar 22%" **understates** the real
  tightening, so it must not be used to predict 15m volume.

Both effects push toward **fewer** cards, which is the safe direction for
this flip. `price_extreme` is deliberately **not** changed before it:
doing so would put the live score on a different scale from the one step 1
measured.

## Every other fixed-bar or fixed-period input, checked

| input | at 15m | reaches dispatch? |
|---|---|---|
| `counter_weekly` trap (168-bar EMA) | 42 hours, not a week | yes; fire rate unchanged (6.9% against 7.1%) |
| `unlimited_upside_risk` trap (365 bars, 2%) | fires on 0.9% of bars against 0.1% | yes, SHORT only |
| `weekly_pivot_break` pattern (168 bars) | 42 hours, not a week | yes, one of 158 L2 patterns |
| EMA200, RSI, MACD, ATR and the other bar-count indicators | same bars, a quarter of the clock time | yes; that is what a 15m chart is |
| `_weekly_bias`, `is_friday_close`, `btc_atr_pct` | computed or None | **no**: no trap reads the first two; the third is None on both lanes |
| `flow_features` (fixed 1h open-interest period) | unchanged | **no**: persisted only |
| p_win calibrator | unchanged | **no**: sizing only, and only with dynamic sizing on |
| leverage | capped at the user's 20x for any stop under 4% | yes; narrower stops hit the cap more often, at a smaller loss per stop |

---

# Original text, 2026-11-14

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
