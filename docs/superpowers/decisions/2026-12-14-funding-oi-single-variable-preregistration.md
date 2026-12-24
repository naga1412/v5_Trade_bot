# Funding rate and OI change against trade outcome — pre-registration

**Status: pre-registration. Written and committed BEFORE the measurement
is run** (operator item O3, 13 December 2026). The git history of this
file is the evidence. Nothing below was chosen after seeing a gap. The
only numbers read so far are the population counts, SDs and design
effects in the tables. No outcome split by funding or OI has been
computed.

## Why this, and why before the brain test

Of the brain's 53 inputs, funding rate and OI change are the two live market
inputs that have never been tested on their own. The others are dead, carry
symbol identity, or were measured null one at a time: L1–L6, atr_pct, and
hour (which covers weekend and asia_open).

If either carries signal, that is a finding about the **scorer**. It would
become a layer with its own test, not something routed through a policy.
This runs before #646 trains any arm (#646, Amendment 1).

The L1–L6 audit's design is not written down anywhere I can find; only
its result is cited (L2 strong − weak +0.064%, 0.64σ, n = 3,865). So this
document states its own design. It does not claim to copy that one.

## The population (as of 2026-12-14 05:30Z)

- **Rows.** Closed shadow trades (`shadow_trades`, `closed_at` and `pnl_pct`
  not null), joined to `shadow_observations` on `signal_id`.
- **Stablecoins excluded.** These are USDC, FDUSD, USD1, BUSD, TUSD and DAI
  against USDT, as the trainer excludes them.
- **Both directions and both timeframes.**
- **Funding at entry** is `components.market.funding_rate`. A row is
  eligible if the value is present and not 0.
- **OI change at entry** is `components.market.oi_delta_24h`. A row is
  eligible if it is not 0 and the trade opened at or after
  2026-08-06 03:00Z, the first non-zero value. Before that it is 0 on every
  row, because the collector did not exist.

A 0 is "not collected", never a reading, so it is excluded and never
treated as zero funding.

| window | funding rows | OI rows | UTC days (F / OI) | SD pnl_pct (F / OI) | day-cluster deff (F / OI) |
|---|---|---|---|---|---|
| PRIMARY: opened and closed before 2026-11-01 | 7,298 | 4,776 | 163 / 87 | 3.263% / 3.146% | 2.82 / 3.67 |
| REPLICATION: opened in [2026-11-01, 2026-12-15 00:00Z), closed by the snapshot | 1,542 so far | 1,486 so far | 44 / 44 | 3.262% / 3.109% | 3.80 / 4.49 |

**Strata (PRIMARY, funding):** LONG 15m 3,127; LONG 1h 1,017; SHORT 15m
2,467; SHORT 1h 687.

**Eligibility is a selection, so it is reported, not assumed away.** Of the
rows missing funding, 74% belong to 34 of 191 symbols that never carry it.
These are likely spot-only listings with no perpetual. For OI the share is
73%. **Every result applies to perpetual-listed symbols only.** The mean
pnl_pct of eligible and ineligible rows is reported in each window.

**Regime.** PRIMARY is sideways_grind and bull_breakout and has no bear.
REPLICATION is mostly bear: bear_crash from 2026-11-25 05:00Z, and every
December trade. The replication is reported split by regime label, with
no verdict attached to the split.

## The hypothesis and the decision it changes

For each variable, two contrasts, both stratified by direction × timeframe:

- **G_raw**: does the variable separate good trades from bad on either side?
  The weighted mean of (top tercile − bottom tercile) mean pnl_pct.
- **G_signed**: does it separate them in opposite directions by side? The
  same, multiplied by +1 for LONG strata and −1 for SHORT strata. Crowding
  predicts this one for funding: a LONG opened while longs pay heavily
  should do worse, and a SHORT then should do better.

| outcome | what changes |
|---|---|
| SIGNAL on either variable | A scorer finding. Next step: a layer design with its own prospective pre-registered test. #646's arm R gains a direct comparator. No live change, no weight change, from this alone. |
| All four NULL | No single-variable effect at this power. #646 runs as amended; H2 (raw state the layers discard) then rests on interactions only, and its prior falls. |
| PRIMARY-ONLY | Not a finding. Recorded. A fresh window would be needed. |

**Two-sided, and why that is not Phase 2's mistake.** Phase 2's model had
already chosen its sign: BOOST meant "better". A negative gap was the
model being wrong, and `abs(sigma) >= 3` let it pass. Here no sign has
been chosen. A layer would be built after the test, with whatever sign
the data gives, so a reliably negative gap is as usable as a positive
one. **The replication must repeat the sign;** that is where direction
is tested.

## The bar

**σ-provenance:** per-trade SD of barriered (TP/SL-clipped) shadow `pnl_pct`, measured 2026-12-14 on each of the four target populations above (funding PRIMARY 3.263%, funding REPLICATION 3.262%, OI PRIMARY 3.146%, OI REPLICATION 3.109%) — `shadow_trades.pnl_pct` joined to `shadow_observations.components->'market'`, the eligibility filters above, stablecoins excluded; day-cluster deff = Σ_day(Σ residual)² ÷ Σ residual², clustered by UTC day of `opened_at`, on the same rows.

The target quantity is the same barriered `pnl_pct`, so σ and target match.

**Past range in this slot.** No funding or OI tercile gap on shadow
pnl_pct has ever been read. The nearest past readings are the other
single inputs on this population, and every one is null: L1–L6
(largest cited, L2 +0.064%, 0.64σ), atr_pct, and hour.

**SE of a tercile gap.** Top and bottom are each about a third of n. The
formula is SE ≈ SD × √(1/n_top + 1/n_bottom) × √deff.

| contrast | n top = n bottom | SE | gap at 3σ | gap at 3σ with 80% power |
|---|---|---|---|---|
| funding, PRIMARY | ≈ 2,433 | 3.263 × 0.02867 × 1.679 = **0.157%** | 0.47% | 0.60% |
| funding, REPLICATION | ≈ 514 | 3.262 × 0.06238 × 1.949 = **0.397%** | n/a | n/a |
| OI, PRIMARY | ≈ 1,592 | 3.146 × 0.03544 × 1.916 = **0.214%** | 0.64% | 0.82% |
| OI, REPLICATION | ≈ 495 | 3.109 × 0.06356 × 2.119 = **0.419%** | n/a | n/a |

**About this SE.** The design effect here is the one for a window's
*mean*. A top-minus-bottom contrast inside the same days usually has a
smaller one, so these SEs are conservative. The verdict uses the
day-clustered bootstrap, not this arithmetic.

**Decision bar.** A gap of 0.30% per trade between top and bottom tercile
is worth building a layer for. That is the size of the bar the BTC trend
filter test used (0.296%). SE ÷ bar is 0.52 (funding) and 0.71 (OI).

**Said here, before running: the test is underpowered for the decision
bar.** A true 0.30% gap would read about 1.9σ (funding) and 1.4σ (OI) on
average, which is most likely NULL. The test resolves gaps of about 0.6%
(funding) and 0.8% (OI) at 80% power. A NULL therefore does **not** rule
out a 0.30% gap.

**Multiplicity.** Four contrasts carry verdicts: two variables × two
estimands. Each is two-sided at |z| ≥ 3.0, so the per-contrast
false-signal rate is ≤ 0.27% and the family rate ≤ 1.08% before the
replication requirement, which only lowers it.

## Acceptance region, and the outcomes it REJECTS

A contrast is a **SIGNAL** iff all three hold:

- **(P1)** |z_primary| ≥ 3.0, where z = G / SE_bootstrap on PRIMARY;
- **(P2a)** G_replication has the same sign as G_primary;
- **(P2b)** z_replication ≥ 1.0 in that direction, i.e. the replication
  gap is at least one of its own SEs on the primary's side of zero.

Every other outcome carries one of these labels:

| label | condition |
|---|---|
| NULL | \|z_primary\| < 3.0 |
| PRIMARY-ONLY | P1 holds; P2a or P2b fails |
| UNCOMPUTABLE | fewer than 2 strata have ≥ 30 trades in both top and bottom terciles, in either window |

**P2b is there because of a weakness in Phase 2 and #646.** Their
replication rule ("within 2 SE of the primary") includes zero whenever
the replication SE is at least half the primary gap. A same-sign
replication of +0.02% would pass it. P2b rejects that.

**Rejected explicitly. Each of these is not a SIGNAL:**
- primary z = ±2.9;
- primary −3.5σ with a replication of +0.4% (opposite sign): PRIMARY-ONLY;
- primary +3.5σ with a replication of +0.05% at SE 0.40% (z 0.1):
  PRIMARY-ONLY;
- a gap in one stratum that the weighted contrast does not carry, which is
  never computed for the verdict;
- an unstratified pooled gap, which is never computed for the verdict;
- any read that includes funding or OI recorded as 0, which is excluded by
  construction;
- a result on the 34 symbols that never carry funding, which is not in the
  population.

**Accepted, as an example:** funding G_signed = −0.55% at SE 0.157%
(z = −3.5), with replication −0.45% at SE 0.40% (z = −1.1 on the same
side).

## The procedure, fixed before running

0. **Step-0 checks, stated before any gap is computed.** If either fires,
   the run stops and reports.
   - The PRIMARY counts per variable must equal this document's (7,298 and
     4,776), because PRIMARY is closed. A difference means the data
     changed, and the change is reported before anything else.
   - If fewer than 2 strata are computable, the variable is UNCOMPUTABLE.
1. **When.** Run after 2026-12-15 00:00Z, when the REPLICATION window
   closes (`opened_at` < 2026-12-15 00:00Z). Trades still open then are
   excluded and their count is reported.
2. **Cut points.** For each stratum, take the 1/3 and 2/3 quantiles
   (`percentile_cont`) of the variable on PRIMARY eligible rows.
   - Bottom is a value below the lower cut and top is a value above the
     upper cut. Values equal to a cut go to the middle.
   - The PRIMARY cuts are applied unchanged to REPLICATION. Nothing is
     re-fitted.
3. **Strata and weights.** A stratum is computable if top and bottom each
   hold ≥ 30 trades in that window. Its weight is its share of the
   window's eligible rows among computable strata.
   - G_raw = Σ w_s (top_s − bottom_s).
   - G_signed = Σ w_s sgn_s (top_s − bottom_s), where sgn is +1 for LONG
     and −1 for SHORT.
4. **Aggregates.** Read-only SQL produces, per (window, variable,
   stratum, bucket, UTC day of `opened_at`): n, Σ pnl_pct, Σ pnl_pct².
   Nothing is written.
5. **SE.** A day-clustered bootstrap: resample UTC days with replacement,
   2,000 replicates, seed 20261214. G is recomputed with the weights fixed
   at the observed values. SE is the replicates' SD. z = G / SE.
6. **Verdict.** Apply P1, P2a and P2b to each of the four contrasts and
   label each one.
7. **Reported every time, no verdict attached:**
   - per-stratum gaps and n;
   - top, middle and bottom means;
   - REPLICATION split by regime label (non-bear November; bear);
   - by month;
   - mean pnl_pct of eligible vs ineligible rows in each window;
   - the bootstrap SE beside this document's arithmetic SE.

## What a null result means

A NULL on all four says this: neither variable separates top from bottom
tercile by about 0.6% (funding) or 0.8% (OI) per trade, at 80% power,
on perpetual-listed symbols. It does **not** exclude a 0.30% gap, the size
that would matter. It does not close #646's arm R, which tests
combinations. It lowers the prior for H2 and nothing more.

Write it as "no single-variable effect of 0.6% / 0.8% or more", never as
"funding and OI carry no information".

## What this does NOT license

- Any live change, flag flip, weight or threshold. A SIGNAL leads to a
  layer design and its own prospective test, nothing else.
- Any claim about the brain. This tests the inputs, not the policy.
- Any claim about spot-only symbols, which carry no funding or OI.
- A causal reading. Funding and OI at entry may stand in for something
  else, such as symbol age, volatility or listing venue.
- A claim about bear markets from PRIMARY, which contains none. Bear is
  in REPLICATION only, and reported, never decided, by regime.
