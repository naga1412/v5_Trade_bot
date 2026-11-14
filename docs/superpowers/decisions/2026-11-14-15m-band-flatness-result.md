# Win rate by score band on 15m — the read. FLAT, replicated.

Executes `2026-11-14-15m-band-flatness-preregistration.md`, committed at
`e12a450` **before** this query ran. Step 1 of the 15m-lane work order.

## Verdict: **FLAT in the clean window. Step 3 proceeds.**

The 1h result is not cited here and was not needed: 15m stands on its
own population, and its dispersion is visibly different — per-cell sd of
`pnl_pct` is **2.44–2.99pp** on 15m against 4.6–4.7pp on 1h, which is the
shadow R-cap binding at 2.03% on this lane. That gap is the data behind
the pre-registration's refusal to import the 1h σ.

## Primary test — window A, `opened_at < 2026-09-08` (clean)

| cell | n | win % | binomial SE | avg pnl_pct | sd | SE |
|---|---|---|---|---|---|---|
| LOW [0.30, 0.36) | 2,726 | **27.95** | 0.860 pp | −0.0457 | 2.4408 | 0.0467 |
| HIGH [0.36, max] | 1,157 | **28.09** | 1.321 pp | +0.0789 | 2.9916 | 0.0879 |

Cell sizes, then the bar, then the estimates — the pre-registered order:

- **Win rate:** Δ(LOW − HIGH) = **−0.14 pp**. SE_diff = √(0.860² + 1.321²)
  = **1.576 pp**; bar = 3× = **4.73 pp**. |Δ| = **0.089σ** → **WITHIN**.
- **Expectancy:** Δ = **−0.1246 pp**. SE_diff = √(0.0467² + 0.0879²) =
  **0.0995**; bar = 3× = **0.299**. |Δ| = **1.25σ** → **WITHIN**.

Both inside the bar. Expectancy is not at zero the way win rate is —
HIGH carries +0.08% against LOW's −0.05% — but 1.25σ is well inside the
pre-registered 3σ, and the rule is the rule.

### By direction (reported, not interpreted — pre-registered as regime)

| cell | n | win % | SE | avg pnl_pct |
|---|---|---|---|---|
| HIGH / LONG | 688 | 31.83 | 1.776 | +0.2024 |
| LOW / LONG | 1,760 | 28.92 | 1.081 | −0.0409 |
| HIGH / SHORT | 469 | 22.60 | 1.931 | −0.1024 |
| LOW / SHORT | 966 | 26.19 | 1.415 | −0.0545 |

LONG and SHORT point in **opposite** directions — for LONG the high band
wins more (Δ −2.91 pp, 1.40σ of its own SE_diff 2.079), for SHORT the
low band wins more (Δ +3.59 pp, 1.50σ of 2.394) — and they cancel in the
pool. Each is within its own bar. This is the shape
`long_short_asymmetry_is_regime_not_edge` describes, and the
pre-registration said in advance it would not be read as edge. It is not.

## Replication — temporal halves of window A

| half | cell | n | win % | SE | avg pnl_pct | SE |
|---|---|---|---|---|---|---|
| H1 | LOW | 852 | 22.54 | 1.431 | −0.2300 | 0.0668 |
| H1 | HIGH | 212 | 28.30 | 3.094 | +0.0891 | 0.1826 |
| H2 | LOW | 1,874 | 30.42 | 1.063 | +0.0381 | 0.0608 |
| H2 | HIGH | 945 | 28.04 | 1.461 | +0.0766 | 0.0996 |

Halves are split at the time midpoint of window A, so their n differ —
shadow volume grew across the window.

- **H1:** Δ win = −5.76 pp; SE_diff = **3.409 pp**; **1.69σ** → within its
  own 3σ bar (10.23 pp). Δ expectancy −0.319 against SE_diff 0.1944 →
  1.64σ, within.
- **H2:** Δ win = +2.38 pp; SE_diff = **1.807 pp**; **1.32σ** → within its
  own bar (5.42 pp). Δ expectancy −0.0385 against 0.1167 → 0.33σ, within.
- Within 2×SE_diff of the primary (−0.14 pp): H1 |−5.62| vs 6.82 ✓;
  H2 |2.52| vs 3.61 ✓.

**The halves disagree in sign** (−5.76 vs +2.38). The pre-registration
stated, correctly this time, that sign agreement is **not** required for
a null — a true zero produces halves scattered either side of it. Both
criteria that *are* required pass. **Replicated.**

## Band trend

| band | range | A (clean): n / win % / SE | B (contaminated): n / win % / SE |
|---|---|---|---|
| 1 | 0.300–0.343 | 2,242 / 28.01 / 0.948 | 1,499 / 30.35 / 1.188 |
| 2 | 0.343–0.387 | 1,039 / 28.20 / 1.396 | 987 / 27.25 / 1.417 |
| 3 | 0.387–0.430 | 415 / 26.99 / 2.179 | 501 / 29.74 / 2.042 |
| 4 | 0.430–0.473 | 145 / 31.72 / 3.865 | 164 / 27.44 / 3.484 |
| 5 | *not interpretable* | 37 / 18.92 / 6.439 | 40 / 15.00 / 5.646 |
| 6 | *not interpretable* | 5 / 20.00 / 17.889 | 2 / 0.00 / — |

Window A, bands 1–4: span **4.73 pp**, and the widest band's own SE is
**3.87 pp**; band 4 vs band 1 is 0.93σ. No trend. Band 4's expectancy
reads +0.568 ± 0.346 (1.6σ above zero at n = 145) — noted, not a finding.

**Bands 5–6 read 18.9% and 20.0%** here where they read 0% at n = 3 on
1h. Both were declared uninterpretable in advance, and the two reads
landing on opposite sides of every other band is the demonstration of
why: at n ≤ 40 these numbers are draws, not estimates.

## Window B — `opened_at ≥ 2026-09-08` (contaminated), reported separately

| cell | n | win % | SE | avg pnl_pct | SE |
|---|---|---|---|---|---|
| LOW | 1,869 | 29.70 | 1.057 | −0.0079 | 0.0489 |
| HIGH | 1,324 | 27.87 | 1.232 | −0.0160 | 0.0642 |

Δ win = +1.83 pp against SE_diff 1.623 → 1.13σ. Also flat — but **no
prediction was made for this window and none is claimed**. Its scores
carry an L2 term fitted to the outcomes being compared, so a flat read
here is information about the contamination (it did not manufacture a
slope), not about the score. The direction split inverts relative to A
(HIGH/LONG 23.72% vs LOW/LONG 28.27%; HIGH/SHORT 30.30% vs LOW/SHORT
31.44%). Not interpreted.

## What this does and does not establish

**Establishes:** on the clean 15m population, the score does not predict
direction. The bar is a volume control at 15m exactly as on 1h, and the
15m lane does not change that character. **Step 3 may proceed.**

**Does not establish:** that any 15m threshold is profitable. Expectancy
is ≈0 in both cells (−0.05% and +0.08%). Flatness means lowering or
raising the bar changes the count, not the edge.

No threshold changed. `MIN_ENTRY_SCORE_*` remain operator-only.

**Population:** `shadow_trades`, `timeframe='15m'`, closed, `abs(entry_score)`
in [0.30, 0.56]. Window A n = **3,883** (2026-05-18 → 2026-09-07),
window B n = **3,193** (2026-09-08 → 2026-11-14). As-of 2026-11-14T14:53Z.
