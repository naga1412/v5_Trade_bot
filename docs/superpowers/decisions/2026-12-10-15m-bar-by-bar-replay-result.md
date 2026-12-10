# 15m volume at each bar: the bar-by-bar replay

**Run 2026-12-10, before the flip.** Script
`backend/scripts/replay_lane_bars.py`. No 15m dispatch data exists yet.

## Verdict

**0.44 is not a drought bar at 15m. It is more likely to flood.** It is
expected to send about 1.3 times what 1h sends now at 0.36.

A single 15m bar *is* less likely to clear 0.44 than a 1h bar is to clear
0.36. But there are four times as many bars, which more than makes up for
it.

| 15m bar | against 1h at 0.36 | cards/day: since 2026-11-26 / 30-day mix | flip times at which trigger 1 fires | flip times with under 10 cards in 24h |
|---|---|---|---|---|
| **0.44** | **1.33x** (1.26 and 1.43) | **31 / 42** | **38% / 58%** | 7% / 5% |
| 0.46 | 1.09x (1.02 and 1.19) | 25 / 35 | 25% / 46% | 10% / 7% |
| **0.48** | **0.85x** (0.79 and 0.94) | **20 / 27** | **10% / 28%** | 21% / 18% |
| 0.50 | 0.62x (0.57 and 0.69) | 14 / 20 | 7% / 16% | 54% / 37% |

In brackets: the 24 core symbols, then 18 others. For scale, the 1h lane at
0.36 passed 40 cards on **10 of 30** days, so a busy day passes 40 already.

## Method

Production's own layer, trap and aggregation code, run on public klines on
both lanes, **every** bar from 2026-11-10T16Z to 2026-12-10T16Z. The gate's
Layer-2 adjustment (+0.10 agree, -0.15 oppose, confidence at least 0.6) is
applied. Cards are then counted as 12h-deduped (symbol, direction)
episodes, as the dedup gate does.

| | symbols | 1h bars | 15m bars |
|---|---|---|---|
| core: spot, in the fleet throughout | 24 | 17,280 | 69,120 |
| rest: 18 other fleet symbols | 18 | 12,960 | 51,840 |

## Calibration, fixed before the run

Pass if the 1h share of bars at or above 0.36 is within 10% of production's,
**and** at or above 0.44 within 25% (62 production bars, so binomial error
alone is 13%).

| 1h share of bars | replay | production | difference | |
|---|---|---|---|---|
| at or above 0.36 | 2.558% | 2.482% | +3.1% | PASS |
| at or above 0.44 | 0.417% | 0.360% | +15.7% | PASS |

Two further checks, both **after** the run:

- **The gate, at 1h.** 1h bars clearing 0.36 with Layer 2 applied: replay
  1,783 (246 LONG, 1,537 SHORT), production 1,749 (244, 1,505).
- **15m itself.** Against the 480 highest-scoring of 623 real 15m shadow
  trades on the core symbols, 94% of replayed scores land within 0.02
  (0 missing). At 0.44: 46 in production, 49 in the replay.

The second run was fixed before it ran: if its 95% symbol interval excluded
the core ratio of 1.26, report both. It did (1.32-1.55), so both are shown
and the pooled 42-symbol ratio is the headline.

## What each column assumes

- **Cards a day** is the pooled ratio times what production's whole fleet
  sent on 1h: 23.1 a day since 2026-11-26 (347 cards, 15 days) and 31.8
  over 30 days (954 cards). The regime gate has been `bear` since
  2026-11-25 and blocks nearly every LONG, so the first figure is the
  nearer guide while it lasts.
- **Trigger 1** was replayed at every hourly flip time, with the 1h
  carry-over in the first 12 hours and the regime gate on. The flip times
  overlap: 673 of them cover about 28 independent days. **Treat these as
  rough odds.** This step is post hoc.
- **Not modelled:** the MTF gates, on either lane (production: 162 of 3,491
  cleared 1h bars; 15m shadow at 0.44: 3 of 90), and futures-only symbols,
  which have no spot klines.
- **Layer-2 pattern weights are flat on both lanes.** At 15m production
  fits them; measured effect on the score, at most 0.021.

## What this does not say

Nothing about quality. The score bands are flat (step 1), so any bar here
sets how many cards are sent, not how good they are.
