# Win rate by score band — pre-registration

**Status: pre-registration.** Committed before the outcome query is run.
Band sizes were read first (counts only, no outcomes) because the test
design depends on which bands have usable n; nothing below was chosen
after seeing a win rate.

## The question

Does the entry score predict **direction** — i.e. does win rate rise with
score — or only **magnitude**? This closes the standing "should we lower
the bar from 0.36 to 0.30" question on measurement rather than on
argument.

## The prediction: FLAT

**Win rate should be flat across score bands.** `a0_closure_scorer_measures_magnitude`
found the scorer measures MAGNITUDE (+8.62σ on MAE_R, confirmed in two
windows) and DIRECTION nil. Win rate is a pure direction question, so a
score that carries no directional information cannot predict it.

If that holds, lowering the bar buys more trades at the same expectancy,
and the decision turns on trade count and capital, not on edge.

## Population, read before designing

`shadow_trades`, `timeframe='1h'`, `closed_at IS NOT NULL`,
`abs(entry_score)` in [0.30, 0.56]. **n = 2,172.** `entry_score` is signed
by direction, so `abs()` is the score magnitude and the sign is the
direction.

| band | range | n | LONG | SHORT |
|---|---|---|---|---|
| 1 | 0.3000–0.3433 | 1,117 | 708 | 409 |
| 2 | 0.3435–0.3866 | 601 | 338 | 263 |
| 3 | 0.3867–0.4299 | 297 | 144 | 153 |
| 4 | 0.4300–0.4729 | 128 | 61 | 67 |
| 5 | 0.4736–0.5140 | 26 | 13 | 13 |
| 6 | 0.5189–0.5348 | 3 | 1 | 2 |

The observed maximum is **0.5348**, so the 0.56 ceiling is never reached
and the top of the requested range is empty rather than thin.

**BANDS 5 AND 6 ARE DECLARED NOT INTERPRETABLE IN ADVANCE** (n = 26 and
3; binomial SE ≈ 9.8pp and ≈ 28.9pp). They will be printed with their SE
and excluded from any trend statement. This is pre-committed because the
failure mode is specific and seductive: with n = 3, a 100% win rate in the
top band is an ordinary coin-flip outcome and would read as "the score
works". A band too small to distinguish 0% from 100% cannot support either
conclusion.

## The primary test is at the real decision boundary

The question is whether to move the bar from **0.36 to 0.30**, so the
decisive contrast is two cells, not six:

- **LOW**: `abs(entry_score)` in [0.30, 0.36)
- **HIGH**: `abs(entry_score)` in [0.36, 0.5348]

Reported pooled and split by direction. Split as well as pooled because
`long_short_asymmetry_is_regime_not_edge` establishes that a LONG/SHORT
gap in this data is regime, so an asymmetry here is **not** to be read as
edge — stated now so it cannot be read that way later.

## σ-provenance

**σ-provenance:** every σ is computed from the cells being compared, in
this same query. Nothing is imported from another population.

- **Win rate** — binomial, `SE = sqrt(p(1-p)/n)` from each cell's own `p`
  and `n`. There is no external win-rate dispersion to import and none is
  used.
- **Expectancy** — the **realised per-cell standard deviation of
  `pnl_pct`**, `SE = sd/sqrt(n)`. `pnl_pct` on `shadow_trades` is a
  **BARRIERED** outcome (TP/SL-clipped), so this is the barriered
  dispersion, ≈2.52pp at the pooled level. The raw close-to-close figure
  (≈20.87pp, 8.3×) is the **wrong** σ for this target and is **not** used
  — importing it is the error the σ-provenance CI check was built for.
- **Decision bar:** `3 × SE_diff`, with
  `SE_diff = sqrt(SE_low² + SE_high²)` from the two cells' own sd and n.
- `pnl_pct` is **already a percent** and is **not** rescaled
  (`recent_perf_probe_100x_inflation_bug`).

## Decision rules, fixed now

Printed in this order: cell sizes, then the bar, then the point estimates.

| read | verdict |
|---|---|
| \|Δ win rate\| **within** 3×SE_diff **and** \|Δ expectancy\| within 3×SE_diff | **FLAT — prediction confirmed.** Lowering the bar is more trades at the same expectancy. The question closes on measurement. |
| win rate **rises toward the LOW band** beyond the bar | **Contradicts the magnitude finding**, and is a bigger result than this request. Report immediately, act on nothing. |
| win rate **rises toward the HIGH band** beyond the bar | Also contradicts "direction nil", and argues **against** lowering the bar. Pre-registered here although the work order named only the low-side case, so that one tail is not treated as surprising while the other is quietly accepted. |

**Replication**, not re-significance: temporal halves of the window must
agree in **sign** and sit within 2×SE_diff of the primary estimate. A
primary result whose halves disagree in sign is not reported as a finding
(`btc_trend_filter_test_failed` is the precedent — halves disagreeing in
sign killed that one).

## Not in scope

**No threshold is changed.** `MIN_ENTRY_SCORE_*` are operator-only. This
measurement produces a number and a verdict, nothing else.

The trade multiple from lowering the bar is reported as the observed
`n(≥0.30) / n(≥0.36)` ratio in this population, rather than quoting the
2.5× from the work order, so the figure carries its own denominator.
