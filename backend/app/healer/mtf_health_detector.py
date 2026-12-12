"""Healer detector C7 -- is the multi-timeframe (MTF) check getting its data?

A card whose timeframes could not be read is withheld (MTF_UNREAD_BLOCKS), so
when the data goes missing the bot goes quiet, which looks like a quiet market.
``mtf_unread_alert`` speaks only once a card has actually been withheld; on a
slow day that can be hours. Two earlier signs, either of which pages:

* the MTF client replaced REBUILD_LIMIT times in WINDOW. Each replacement
  heals the check, so a leak that keeps coming back never shows as an outage.
* less than COVERAGE_FLOOR of the votes read over WINDOW, whatever the cause.

WHERE THE NUMBERS COME FROM

COVERAGE_FLOOR is per lane, each from that lane's own coverage.

15m: 95%. In the lane's first 25 hours (12-11 06:57Z to 12-12 07:47Z, 100
bars, 47 to 56 pairs each) 97 bars read every vote; the other three read
98.0%, 99.3% and 85.6% (16:15Z: 6 of 51 pairs unread and 8 more timeframes,
cleared by the next bar). Over the window the worst was 98.4%. One wholly dead bar of 9 is 88.9%,
so 95% pages on the first bar a wedge empties, and stays quiet through two
more bursts like 16:15Z in the same two hours. It does not page on one bad
bar: that would have paged on 16:15Z, which needed nothing done.

1h: 78%, the 1st percentile of two-hour coverage from 10 November to 11
December 2026 (550 hours outside an outage; 100% in 456 of them, 89% at the
5th percentile, 57% at worst). That period had the leak in it: the worst hours
were all the 03:00 close, so this floor was set to sit below the defect, not
to catch it. Nothing has been measured on 1h since, so it stays until 1h runs
again and can be re-read. 50% would not do: the worst broken state measured,
the client replaced at every close, still reads 51%.

REBUILD_LIMIT: 0 replacements in 1,280 load-test rounds, against one per round
when the leak is forced.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.core.scoring.mtf_confluence import (
    TIMEFRAMES,
    pool_rebuilds_since,
    unread_timeframes,
)
from app.healer.findings import HealerFinding
from app.ws.lane import live_lane_timeframe

DETECTOR_NAME: str = "mtf_health"

WINDOW = timedelta(hours=2)
COVERAGE_FLOOR: dict[str, float] = {"15m": 0.95, "1h": 0.78}
MIN_BARS: int = 30
REBUILD_LIMIT: int = 3
REPEAT_EVERY = timedelta(hours=6)
# How much worse it must get to page again before REPEAT_EVERY is up.
WORSE_REBUILDS: int = 3
WORSE_COVERAGE: float = 0.20

# Create this in the running container and the next tick pages with the reading
# it has, whatever that is. It is the only proof that this process runs the alarm.
DRILL_FILE = Path("/tmp/drill_mtf_health")  # noqa: S108

_BAR_LENGTH = {"15m": timedelta(minutes=15), "1h": timedelta(hours=1)}

# alarm -> (when it last paged, how bad it was then). In memory on purpose: a
# restart that has not cured it should say so.
_paged: dict[str, tuple[datetime, float]] = {}


def _due(alarm: str, now: datetime, badness: float, worse_by: float) -> bool:
    """Page on a new problem, a worse one, or one still there REPEAT_EVERY later.

    The disk watchdog only paged on something new, so it fell silent while the
    disk went on filling.
    """
    if alarm in _paged:
        at, was = _paged[alarm]
        if now - at < REPEAT_EVERY and round(badness - was, 6) < worse_by:
            return False
    _paged[alarm] = (now, badness)
    return True


async def _coverage(
    session_factory: async_sessionmaker[AsyncSession], now: datetime,
) -> tuple[int, float]:
    """(bars, share of their timeframes that were read) over WINDOW."""
    tf = live_lane_timeframe()
    async with session_factory() as session:
        rows = (await session.execute(
            sa.text(
                "SELECT mtf_directions_json FROM predictions "
                "WHERE timeframe = :tf AND ts >= :since AND ts <= :now"
            ),
            # ts is the bar's OPEN; the bar is scored one length later.
            {"tf": tf, "since": now - WINDOW - _BAR_LENGTH[tf], "now": now},
        )).scalars().all()
    if not rows:
        return 0, 1.0
    unread = sum(
        len(unread_timeframes(json.loads(v) if isinstance(v, str) else v))
        for v in rows
    )
    return len(rows), 1 - unread / (len(rows) * len(TIMEFRAMES))


async def detect_mtf_health(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
) -> list[HealerFinding]:
    now = now or datetime.now(timezone.utc)
    found: list[HealerFinding] = []

    rebuilds = pool_rebuilds_since(now - WINDOW)
    if rebuilds < REBUILD_LIMIT:
        _paged.pop("rebuilds", None)
    elif _due("rebuilds", now, rebuilds, WORSE_REBUILDS):
        found.append(HealerFinding(
            DETECTOR_NAME, "critical",
            f"The multi-timeframe check has replaced its Binance client "
            f"{rebuilds} times in 2 hours; normal is 0. Each replacement "
            f"repairs it, but it keeps leaking connections, and each time some "
            f"pairs go unread for one bar.",
            {"rebuilds": rebuilds},
        ))

    drill = DRILL_FILE.exists()
    DRILL_FILE.unlink(missing_ok=True)
    floor = COVERAGE_FLOOR[live_lane_timeframe()]
    bars, coverage = await _coverage(session_factory, now)
    if bars < MIN_BARS:
        pass  # too little to say it is broken, or that it has recovered
    elif coverage >= floor and not drill:
        _paged.pop("coverage", None)
    elif drill or _due("coverage", now, 1 - coverage, WORSE_COVERAGE):
        effect = (
            "Cards missing that data are being held back."
            if get_settings().MTF_UNREAD_BLOCKS
            else "Cards are going out without the full check."
        )
        found.append(HealerFinding(
            DETECTOR_NAME, "critical",
            f"{'DRILL. ' if drill else ''}"
            f"The multi-timeframe check read only {coverage:.0%} of its data "
            f"in the last 2 hours; normal is 100%, and this alarm is at "
            f"{floor:.0%}. {effect}",
            {"coverage": round(coverage, 4), "bars": bars},
        ))
    return found


def reset_for_tests() -> None:
    _paged.clear()


__all__ = ["COVERAGE_FLOOR", "REBUILD_LIMIT", "detect_mtf_health"]
