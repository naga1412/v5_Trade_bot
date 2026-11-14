# Win rate by score band on 15m — pre-registration

**Status: pre-registration.** Committed before the outcome query is run.
Band sizes were read first (counts only, no outcomes) because the design
depends on which bands have usable n; nothing below was chosen after
seeing a win rate.

## Why this is its own test, and why the 1h result is NOT cited

The 1h band test (`2026-11-14-score-band-win-rate-preregistration.md`,
FLAT at 0.045σ) **does not carry across timeframes** and is not support
here. 15m is a different population: different ATR, different hold
(median 2.07h), a shadow R-cap that binds at 2.03% on 15m against 10.48%
on 1h (`shadow_live_geometry_divergence_by_lane`), and — the reason this
test has two windows — a scoring input that was flat on 1h and
**fitted-to-outcomes on 15m**.

## THE CONTAMINATION RULE FIRES, so there are two windows

The project's standing rule (`fitted_object_sort_audit`): *"15m + window
after 2026-09-08 + sorted by entry_score/effective_score/L2 score +
comparing outcome means ⇒ needs the untrained-baseline treatment."* A
15m band test is exactly that shape. L2 `pattern_stats` has been live on
15m since **2026-09-08** (`COLD_START_THRESHOLD` 50 there, 100,000
elsewhere), so post-09-08 15m scores carry a term fitted to the very
outcomes being measured — a band-vs-win-rate comparison on that window
is partly a model reading its own training labels.

| window | role | why |
|---|---|---|
| **A — `opened_at < 2026-09-08`** | **PRIMARY** | clean by construction: L2's prior was flat, no outcome-fitted input in the score |
| B — `opened_at ≥ 2026-09-08` | SECONDARY, reported separately | contaminated; named as such on every figure, never pooled with A |

Split on `opened_at`, not `closed_at`: `entry_score` is computed at
entry, so the contamination enters at open.

## Population, read before designing (counts only)

`shadow_trades`, `timeframe='15m'`, `closed_at IS NOT NULL`,
`abs(entry_score)` in [0.30, 0.56]. `entry_score` is signed by direction,
so `abs()` is the magnitude.

| band | range | A: n | A: L/S | B: n | B: L/S |
|---|---|---|---|---|---|
| 1 | 0.300–0.343 | 2,242 | 1,456 / 786 | 1,499 | 818 / 681 |
| 2 | 0.343–0.387 | 1,039 | 648 / 391 | 987 | 446 / 541 |
| 3 | 0.387–0.430 | 415 | 247 / 168 | 501 | 171 / 330 |
| 4 | 0.430–0.473 | 145 | 77 / 68 | 164 | 62 / 102 |
| 5 | 0.473–0.517 | 37 | 17 / 20 | 40 | 18 / 22 |
| 6 | 0.517–0.560 | 5 | 3 / 2 | 2 | 0 / 2 |
| **total** | | **3,883** | | **3,193** | |

Window A spans 2026-05-18 → 2026-09-07. Window B spans 2026-09-08 →
2026-11-14.

**BANDS 5 AND 6 ARE DECLARED NOT INTERPRETABLE IN ADVANCE** in both
windows (n ≤ 40; binomial SE ≥ 7.6pp, and ≥ 20pp at n = 5). They are
printed with their SE and excluded from any trend statement. Pre-committed
for the same reason as on 1h: at these n a 0% or 100% band is an ordinary
coin-flip outcome and would read as a result in either direction.

## The primary test is at the real decision boundary

The question behind the 15m lane is whether the score bar transfers, so
the decisive contrast is two cells, not six:

- **LOW**: `abs(entry_score)` in [0.30, 0.36)
- **HIGH**: `abs(entry_score)` in [0.36, max]

Reported pooled and by direction. By direction as well because
`long_short_asymmetry_is_regime_not_edge` establishes a LONG/SHORT gap in
this data is regime — stated now so an asymmetry here is **not** read as
edge later.

## σ-provenance

**σ-provenance:** every σ is computed from the cells being compared, in
this same query, within the same window. Nothing is imported from another
population, another timeframe, or the other window.

- **Win rate** — binomial, `SE = sqrt(p(1-p)/n)` from each cell's own `p`
  and `n`.
- **Expectancy** — the **realised per-cell standard deviation of
  `pnl_pct`**, `SE = sd/sqrt(n)`. `pnl_pct` on `shadow_trades` is a
  **BARRIERED** outcome (TP/SL-clipped, and on 15m the shadow R-cap binds
  at 2.03% of trades), so this is the barriered dispersion for this lane.
  The 1h per-cell sd (≈4.6–4.7pp) is **not** used — it is a different
  lane's dispersion — and the raw close-to-close figure is not used either.
- **Decision bar:** `3 × SE_diff`, `SE_diff = sqrt(SE_low² + SE_high²)`
  from the two cells' own sd and n, computed separately for window A and
  window B.
- `pnl_pct` is **already a percent** and is **not** rescaled.

## The prediction: FLAT, in window A

The scorer measures magnitude, not direction
(`a0_closure_scorer_measures_magnitude`), and win rate is a direction
question. So in the **clean** window, win rate and expectancy should not
differ between LOW and HIGH beyond the bar.

No prediction is made for window B. It is reported, with its
contamination named, so the operator can see whether the fitted L2 term
moved the shape — that is information about the contamination, not about
the score.

## Decision rules, fixed now, evaluated on window A

Printed in this order: cell sizes, then the bar, then the point estimates.

| read | verdict |
|---|---|
| \|Δ win rate\| **within** 3×SE_diff **and** \|Δ expectancy\| within 3×SE_diff | **FLAT — prediction confirmed on 15m.** Step 3 proceeds. |
| win rate **rises toward the LOW band** beyond the bar | **STOP AND REPORT.** Contradicts the magnitude finding; far larger result than this build. Act on nothing. |
| win rate **rises toward the HIGH band** beyond the bar | **STOP AND REPORT.** Also contradicts "direction nil", and argues the bar is a quality control at 15m. Pre-registered so neither tail is quietly accepted. |

The work order's instruction is explicit and is the rule: *"If the bands
are NOT flat on 15m, stop and report."* Either tail stops the build.

**Replication**, stated correctly for a null this time (the 1h run
exposed a soft edge in my rule): temporal halves of window A must each be
**individually within their own 3×SE_diff bar**, and each within
2×SE_diff of the primary estimate. Sign agreement between halves is
**not** required — for a true zero, halves scattering either side of zero
is the expected behaviour, and demanding agreement would reject a
confirmed null with a test built for a positive.

## Not in scope

No threshold is changed. `MIN_ENTRY_SCORE_*` are operator-only. This
measurement produces a number and a verdict; the verdict gates whether
Step 3 starts.
