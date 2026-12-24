# Dispatch-time liquidity check: live and consequential

Recorded 2026-12-11 at the operator's request, from the 15m trial read-back.

## Closed: "is the dispatch-time depth check live?"

It is. For every symbol outside `established_top20`, `_maybe_dispatch` re-reads
the order book before any gate and drops the signal if the book is too thin.

| cohort | dropped at 15m, first 45 min | dropped at 1h, since 2026-11-27 |
|---|---|---|
| `futures_poll` | 7 of 28 | 349 of 2,276 |
| `liquidity_added_spot` | 4 of 43 | 529 of 5,205 |
| `established_top20` (exempt) | 0 of 68 | exempt |

Populations: directional signals on the live lane. A dropped signal leaves no
`dispatch_decisions` row, so it has to be counted as a signal without one.

The 15m lane runs the check four times as often. It reads 100 book levels, which
on a fine-tick book (BTW) covers about 30 of the 50 bps it is meant to measure,
so part of that symbol's suppression is truncation.

## Still open: "does entry-time depth predict the outcome?"

That is the Phase A item (A4, `2026-10-21-phase-a-preregistration.md`), parked
until cards had carried dispatch-time depth long enough to test (#555, about
late November 2026). Seeing the check fire does not answer it.
