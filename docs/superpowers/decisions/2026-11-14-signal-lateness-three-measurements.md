# Signal lateness — three measurements

Executes the 2026-11-14 work order. Read-only throughout; no threshold
changed. Population and as-of on every figure.

---

## 1. Is dedup eating first crossings? **NO — and the test reverses**

**Population:** 1,587 `suppressed_telegram_dedup` decisions, 1h, all
cohorts, 101 symbols, 30d to **2026-11-14T09:41Z**. 1,018 `sent_telegram`
in the same window, so dedup suppresses **60.9% of the 2,605 signals that
reach it** — confirming the work order's ~60% independently.

**The reconstruction is validated, not assumed.** The suppressor was found
by re-running the gate's own query (`MAX(telegram_signals.sent_at)` for
that `(symbol, direction)` before the decision) rather than by parsing its
formatted `detail` string: **1,587 of 1,587 paired, 0 with no findable
suppressor, and 1,587 detail-string cross-checks with 0 disagreements**
beyond 3 minutes. The audit's predicate and production's agree on every
row.

### (a) Gap and price move

| statistic | value |
|---|---|
| gap hours | median **4.00**, p25 2.00, p75 7.00, p90 10.00, max 12.00 |
| \|move\| % | median **1.25**, p75 2.71, p90 4.87, max 74.31 |
| signed move toward the signal's direction | median **+1.01%**, mean +2.00% |

| price had already moved ≥ | n | share of priced |
|---|---|---|
| 0.5% | 1,198 | 75.5% |
| 1.0% | 903 | 56.9% |
| 2.0% | 558 | 35.2% |
| 4.0% | 206 | 13.0% |

**THE SIGN IS THE WHOLE INTERPRETATION, and it inverts the hypothesis.**

| | n | share |
|---|---|---|
| moved **WITH** the signal — already running, so a **CHASE** | **1,253** | **79.0%** |
| moved **AGAINST** it — pullback, so a genuinely **NEW setup** | 334 | 21.0% |

"The price moved 4%" is evidence of a new move only if it moved *against*
the signal and then re-crossed. If it moved *with* the signal, the move was
already underway and a fresh card is a **later, worse entry on the same
move** — which the gate arguably *should* suppress. 79% are that case.

The work order's own example — "a suppressed signal 11h later on a coin
that has since moved 4%" — turns out to describe 206 real events, and the
large majority of them are chases. The **worst 15 by move are all LONG on
newly-listed meme coins**, with `IRYS/USDT` appearing six times on
2026-10-23 at 33–74% and gaps of 5–11h. A card fired after a coin has run
74% is the definition of late.

Among the genuinely-new 21%:

| pulled back ≥ then re-crossed | n | share of priced |
|---|---|---|
| 0.5% | 195 | 12.3% |
| 1.0% | 105 | 6.6% |
| **2.0%** | **39** | **2.5%** |
| 4.0% | 9 | 0.6% |

**Concentration control** (the universe self-selects newly-listed meme
coins, so a few pump days can carry a tail): the ≥2% set is **558 events
across 89 symbols**, top-5 only 16.8%. Excluding those five: n=1,408,
median 1.17%, ≥2% **33.0%**, ≥4% **11.2%** — against 35.2% / 13.0% for the
full set. **Not a concentration artifact.** Only the extreme tail is
concentrated.

### (b) Gap in bars — the key *is* coarse, but that is not the defect

| gap | n | share |
|---|---|---|
| <1 h | 112 | 7.1% |
| 1–2 h | 283 | 17.8% |
| 2–4 h | 327 | 20.6% |
| 4–8 h | 529 | 33.3% |
| 8–11 h | 269 | 17.0% |
| 11–12 h | 67 | 4.2% |
| **≥12 h** | **0** | **0.0%** |

The ≥12h bucket being empty is correct by construction (the gate only
suppresses below the cooldown) and is a check on the measurement, not a
result.

**Only 7.1% of suppressions are the <1h repeat-spam case the gate was
built for.** 75.1% are ≥2h and **21.2% are ≥8h**. So the right tail the
work order predicted is real: the `(symbol, direction)` key is coarse. But
(a) shows what sits in that tail is mostly continuation, not novelty.

### (c) First crossing after a quiet period

Definition stated rather than implied: no dispatch decision of any outcome
for that `(symbol, direction)` in the **24h before the suppressing send**
(two cooldown windows, so the suppressor was not itself part of a burst).

**39 of 1,587 — 2.5%.** Of those, 16 with a ≥2% move and 8 with ≥4%.

**Two independent definitions of "genuinely new" converge on ~2.5%:** the
≥2% *pullback-then-re-cross* cut (39 events) and the ≥24h-quiet cut (39
events). That agreement is the strongest part of this result — it is not
one arbitrary threshold.

### Verdict

**Not a material defect.** The genuinely-new-setup population the gate
silences is **~2.5%, ≈39 events in 30 days, ≈1.3/day**, against 1,018 cards
actually sent.

**And the proposed fix would backfire if built on \|move\|.** A
price-change condition keyed on absolute movement would re-admit the
**558-event (35.2%) chase population** — making the gate markedly more
permissive in exactly the wrong direction. If a move-based condition is
ever added it **must be signed**: pullback-against-then-re-cross, not
\|Δprice\|. That is a non-obvious consequence and it is the main
deliverable of this item.

---

## 2. End-to-end latency — **23 seconds. Structural, not a bug**

**Population:** 1,018 `sent_telegram` decisions, 1h, 30d, **0 unmatched**
to a `telegram_signals` row.

| stage | median | p90 | min / max |
|---|---|---|---|
| bar close → dispatch-decision row | **23.78 s** | 54.33 s | 14.13 s / 3534.28 s |
| dispatch-decision row → Telegram send | **−0.45 s** | −0.37 s | −12.53 s / −0.33 s |
| **bar close → Telegram send** | **23.22 s** | **53.30 s** | 13.04 s / 3533.92 s |

**There is no avoidable delay in the pipeline.** Median 23.2 s from bar
close to Telegram, p90 53.3 s. The single 59-minute maximum is one outlier.

Said plainly, as the work order asked: **the only delay is the 1h bar
boundary.** A setup that becomes true at 09:05 waits until 10:00:23 — a
mean wait of ~30 minutes and up to ~59. Item 3 / a shorter lane is the only
lever; there is nothing to optimise in the send path.

Two honest notes:

- **The negative middle stage is not negative latency.** `_send_telegram_signal`
  runs *before* `record_dispatch_decision` writes its row, so `sent_at`
  precedes `created_at` by ~0.45 s. Worth knowing because it means
  `dispatch_decisions` is a post-send record, not a pre-send one.
- **"Score written" has no timestamp.** `predictions` carries only `ts`
  (candle open) and no insert column, so bar-close→score cannot be
  separated from score→gate. Since the *total* is 23 s, the unmeasured
  split is bounded above by 23 s and cannot hide anything material — but
  it is a gap, not a measurement.

---

## 3. Win rate by score band — **FLAT. Prediction confirmed**

Executes `2026-11-14-score-band-win-rate-preregistration.md`, committed at
`6ce3041` **before** this query ran.

**Population:** 2,172 closed 1h `shadow_trades`, `abs(entry_score)` in
[0.30, 0.56]. Observed max **0.5348** — the 0.56 ceiling is never reached.

### Primary test, at the real decision boundary

| cell | n | win % | binomial SE | avg pnl_pct | sd | SE |
|---|---|---|---|---|---|---|
| LOW [0.30, 0.36) | 1,395 | **28.10** | 1.203 pp | **+0.0470** | 4.7089 | 0.1261 |
| HIGH [0.36, max] | 777 | **28.19** | 1.614 pp | **−0.0419** | 4.6106 | 0.1654 |

Cell sizes, then the bar, then the estimates — in the pre-registered order:

- **Win rate:** Δ = −0.09 pp; SE_diff = √(1.203² + 1.614²) = **2.013 pp**;
  bar = 3× = **6.04 pp**. |Δ| = **0.045σ** → **WITHIN**.
- **Expectancy:** Δ = +0.0889 pp; SE_diff = √(0.1261² + 0.1654²) =
  **0.2080**; bar = 3× = **0.624**. |Δ| = **0.427σ** → **WITHIN**.

Direction split (reported because `long_short_asymmetry_is_regime_not_edge`
says a gap here is regime, **not** edge): LONG 27.20% vs 27.18%, SHORT
29.67% vs 29.15%. No directional story.

### Band trend

| band | range | n | win % | SE |
|---|---|---|---|---|
| 1 | 0.300–0.343 | 1,117 | 28.47 | 1.350 |
| 2 | 0.343–0.387 | 601 | 27.79 | 1.827 |
| 3 | 0.387–0.430 | 297 | 26.94 | 2.574 |
| 4 | 0.430–0.473 | 128 | 29.69 | 4.038 |
| 5 | *not interpretable* | 26 | 30.77 | 9.052 |
| 6 | *not interpretable* | 3 | 0.00 | — |

Bands 1–4 span **2.75 pp**, which is **smaller than band 4's own SE
(4.04 pp)**. No trend.

**Band 6 reads 0.00% at n=3** — and that is why it was declared
uninterpretable *in advance*. At n=3 both 0% and 100% are ordinary
coin-flip outcomes, and a 100% there would have read as "the score works".
The pre-registration protected both tails equally.

### Replication, and an edge in my own rule

Temporal halves, Δ(LOW − HIGH) on win rate: **H1 +1.68 pp** (0.46σ of its
own SE_diff 3.664), **H2 −0.78 pp** (0.32σ of 2.425). The halves
**disagree in sign**.

The pre-registration said a primary whose halves disagree in sign is not
reported as a finding. **That rule was written for a non-null primary and
does not fit a null one** — for a true zero, halves scattering either side
of zero is exactly the expected behaviour, and demanding sign agreement
would reject a confirmed null for failing a test designed to catch a false
positive. The applicable criterion is that each half be individually
within its own bar, and both are (0.46σ and 0.32σ). **Third
pre-registered rule in this project with a soft edge**; recorded rather
than resolved quietly.

### Verdict and the number that matters

**FLAT, confirmed, replicated.** Lowering the bar 0.36 → 0.30 gives
**2,172 / 777 = 2.80× the trades** (the work order's 2.5×, measured on this
population) at a win rate indistinguishable from identical — 28.10% vs
28.19%, 0.045σ apart.

**But "the same expectancy" is the same ≈ZERO expectancy**: +0.047% and
−0.042% per trade, both inside their own SE of zero. 2.80× the trades at
nil expectancy multiplies fee drag and variance without multiplying edge.
The question the measurement closes is "does the score predict direction" —
answer **no**, consistent with `a0_closure_scorer_measures_magnitude`. It
does **not** establish that lowering the bar is profitable, and nothing
here argues for doing it.

No threshold changed. `MIN_ENTRY_SCORE_*` remain operator-only.

---

## Not commissioned — a 15m live lane, costed

**Three sites, and one of them is not where the work order expected.**
`KEEPALIVE_TIMEFRAME = "1h"` (`ws/keepalive.py:103`) and
`FUTURES_POLL_TIMEFRAME = "1h"` (`ws/futures_poll.py:299`) are **module
constants that appear nowhere in `config.py`** — confirmed not
settings-driven. The third is **not** a `main.py` default: `main.py`
contains **zero** `timeframe` references. It is `healer/detectors.py`,
which imports `KEEPALIVE_TIMEFRAME` and whose worker-capacity arithmetic
reads "20 × 1h = 20 pairs" (line 334) — one timeframe per symbol, baked
into the expected-worker count. That matters more than a default would:
flipping the lane without it would leave the healer's expectation wrong, so
it would page or fall silent incorrectly rather than fail visibly.

**The gain is latency only.** Item 2 shows the pipeline costs 23 s and the
whole delay is the bar boundary, so a 15m lane fires **up to 45 minutes
earlier at the same score bar** — the population and its quality are
unchanged, which is what makes this a latency fix and not a prediction
change. **Card volume ~4×**, on top of item 3's finding that expectancy is
≈0, so it multiplies trades and fees without multiplying edge; the dedup
interaction also changes, since a 12h cooldown spans 48 bars at 15m
instead of 12.

**Two known 15m caveats stand**, both already recorded: `realized_vol_20d`
is structurally impossible at 15m (20 *days* of 15m bars is not what the
field computes), and L2 `pattern_stats` has been **fitted to outcomes on
15m since 2026-09-08** (threshold 50 there versus 100,000 elsewhere), so
any 15m scoring inherits a fitted object the 1h lane does not. Neither is
a blocker, both are prerequisites to state before the lane is believed.

**Costed, not built.** Nothing in this item was implemented.
