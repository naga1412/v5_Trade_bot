"""The live lane's timeframe, read in ONE place, at spawn time.

There are three places a live prediction worker is spawned, and before
2026-12-06 each decided its timeframe on its own:

* the keepalive spot fleet  -- ``keepalive.KEEPALIVE_TIMEFRAME = "1h"``
* the futures_poll fleet    -- ``futures_poll.FUTURES_POLL_TIMEFRAME = "1h"``
* the BTC/USDT singleton    -- ``start_background_worker()`` calling
  ``run_live_prediction()`` with no arguments, so its def-time
  ``timeframe: str = "1h"`` default won

plus a fourth thing that has to agree with all three: the fleet's
singleton exclude, ``{("BTC/USDT", "1h")}``, matched as a (pair,
timeframe) tuple. Moving the first two to 15m and not the others would
have left BTC on 1h, and -- worse -- the fleet's exclude would no longer
have matched ``("BTC/USDT", "15m")``, so the fleet would have spawned a
second BTC worker beside the singleton: two writers on one
(symbol, timeframe), the hash-chain conflict the exclude exists to stop.

So every one of them now asks this module, and this module asks
``Settings.LIVE_LANE_TIMEFRAME``.
"""
from __future__ import annotations

# The symbol the dedicated singleton worker serves. The fleet excludes it
# at whatever timeframe the lane runs, because the singleton runs it there.
SINGLETON_SYMBOL: str = "BTC/USDT"


def live_lane_timeframe() -> str:
    """The configured live lane timeframe, read now -- not at import."""
    from app.config import get_settings

    return get_settings().LIVE_LANE_TIMEFRAME


def singleton_exclude(timeframe: str) -> frozenset[tuple[str, str]]:
    """The (pair, timeframe) the fleet must not spawn, on the given lane."""
    return frozenset({(SINGLETON_SYMBOL, timeframe)})


__all__ = ["SINGLETON_SYMBOL", "live_lane_timeframe", "singleton_exclude"]
