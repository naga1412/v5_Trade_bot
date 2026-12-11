# The MTF check went dead for days, and the gate let cards through

**Date:** 2026-12-11
**Status:** accepted by the operator, 2026-12-11. Withhold, not label.

## What was happening

The multi-timeframe (MTF) check would stop reading any data and stay that way
until the backend restarted, for hours or days at a time. From 2026-11-10 to
2026-12-11, 221 of 1,025 cards (22%) went out without the check.

When only some timeframes failed, the opposite happened. A dead timeframe was
recorded as a vote of 0, which the gate counts as "does not agree", so cards
whose readable timeframes all agreed were blocked.

## Why the data stopped

A candle close fires 140-280 requests at a pool of 20 connections, so most wait
inside the pool. Version 1.0.9 of httpcore, which prod runs, has a leak: a
request that times out just as the pool hands it a new connection leaves that
connection in the pool for ever. After 20 leaks the pool is full and every
request times out until the process restarts.

Reproduced on prod's httpx 0.28.1 and httpcore 1.0.9. A burst of 282 requests
filled the pool with 20 dead connections by its second round, and a single
request on the quiet pool afterwards still timed out. With at most 20 requests
let through at once, 282 of 282 succeeded in every round, with no dead
connections and no added time.

## Is the leak gone?

The lock-up is. The bug in httpcore is not. A request cancelled part-way can
still leak a connection, however few run at once. Two things stop that
becoming an outage: no request waits inside the pool any more, and the first
pool timeout replaces the client, so a full pool costs one candle's reads
instead of everything until a restart.

Do not count on the 03:30 UTC restart to clear it. It did not happen on 6, 8,
9 or 10 December, and the check was dead for 66 hours.

## What changed

1. **The cause.** At most 20 requests run at once, so none waits inside the
   pool. If a pool timeout happens anyway, the client is replaced.
2. **The rule.** An unread timeframe is unknown. The gate gives the answer six
   read timeframes would have given, or withholds the card as
   `blocked_mtf_unread`. The ADX gate, which reads the same six timeframes,
   follows the same rule. With all six read, nothing changes.
3. **The alert.** A withheld card sends a Telegram message, at most one an hour.

## The decision: withhold, not send with a label

Under it, none of the 221 unchecked cards would have gone out;
they would have been tried again on each new bar. `MTF_UNREAD_BLOCKS=false`
puts the old behaviour back.

## Left alone

- **Stop-loss cooldown** (`cooldown_compute.py`) treats a missing agreement as
  0. It can only withhold a card, on a symbol that was just stopped out.
- **Waiting for a slot has no time limit.** If Binance is slow enough for every
  request to take its full 2 seconds, the last symbol's check finishes about
  28 seconds after the close.

## Standing rule: save the container log before recreating it

Recreating a container deletes its log, and prod keeps no other copy. Before
any recreation that holds baseline evidence, run
`scripts/dump_container_log.sh`. Production deploys now do it automatically. A
failed save shows as a warning and does not stop the deploy. A manual env flip
(`docker compose up -d backend`) does not go through the deploy script, so run
it by hand first.
