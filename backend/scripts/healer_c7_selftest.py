"""Prove that the MTF alarm (healer C7) reaches the operator's phone.

A unit test shows the alarm's arithmetic is right. It does not show that a real
failure produces a message somebody receives, which is how every other watchdog
here has failed. So this breaks the real thing and lets the alarm find it:

1. the real outage of 7-10 December, read from the real predictions table;
2. the MTF client's connections all lost, three times, then three more;
3. real MTF reads for live pairs, part of them while the client is dead, then
   more of them.

Each is a page, and 2 and 3 must page a second time because it got worse. In
between, the alarm must stay quiet. Messages go through the real healer tick to
the Telegram chat the trade cards go to, marked as a drill.

It runs in its own process, so the live lane's client is not touched, and it
writes nothing to the database: the reads in 3 are held in memory.

    docker compose exec -T backend python scripts/healer_c7_selftest.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402
import sqlalchemy as sa  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.core.scoring import mtf_confluence as mtf  # noqa: E402
from app.core.scoring.types import Direction  # noqa: E402
from app.healer import mtf_health_detector as c7  # noqa: E402
from app.healer import runner  # noqa: E402
from app.ops import alert_routing  # noqa: E402

BINANCE = "https://api.binance.com/api/v3/time"
REAL_OUTAGE = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
READ_OK, READ_DEAD, READ_DEAD_MORE = 19, 13, 20

# Responses never read: each one is a connection its pool cannot have back.
_held: list[httpx.Response] = []


async def lose_every_connection(client: Any, url: str) -> None:
    """Leave *client* as the wedge did: every connection taken, none returned."""
    http = client.http
    _held.extend(await asyncio.gather(*[
        http.send(http.build_request("GET", url), stream=True)
        for _ in range(mtf._SHARED_POOL_MAX_CONNECTIONS)
    ]))


async def break_client(times: int, url: str) -> None:
    """Wedge the client and let a real fetch run into it, *times* times."""
    for _ in range(times):
        client = mtf.get_rate_client()
        await lose_every_connection(client, url)
        await mtf._fetch_one_tf(
            client, "BTCUSDT", "1h", url=url, cache_get=lambda *_: None,
        )


async def read_votes(symbols: Sequence[str]) -> list[dict[str, int]]:
    """The votes live would store for one close of *symbols*."""
    mtf._KLINE_CACHE.clear()
    got = await asyncio.gather(
        *[mtf.compute_mtf_confluence(s, Direction.LONG) for s in symbols],
    )
    return [m.directions if m else {} for m in got]


def share_read(votes: list[dict[str, int]]) -> float:
    unread = sum(len(mtf.unread_timeframes(v)) for v in votes)
    return 1 - unread / (len(votes) * len(mtf.TIMEFRAMES))


class Bars:
    """A predictions table in memory, so the drill's bars never touch prod's."""

    def __init__(self) -> None:
        self._engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.sessions = async_sessionmaker(self._engine)

    async def add(self, votes: list[dict[str, int]]) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(sa.text(
                "CREATE TABLE IF NOT EXISTS predictions "
                "(timeframe TEXT, ts TEXT, mtf_directions_json TEXT)"
            ))
            for v in votes:
                await conn.execute(
                    sa.text("INSERT INTO predictions VALUES (:tf, :ts, :v)"),
                    {"tf": c7.live_lane_timeframe(),
                     "ts": datetime.now(timezone.utc), "v": json.dumps(v)},
                )


class Phone:
    """What was sent, and Telegram's receipt for it."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, int | None]] = []
        self._receipt: int | None = None
        watch = logging.Handler()
        watch.emit = self._see  # type: ignore[method-assign]
        log = logging.getLogger("app.ops.alert_routing")
        log.addHandler(watch)
        log.setLevel(logging.INFO)

    def _see(self, record: logging.LogRecord) -> None:
        if isinstance(record.args, dict) and record.args.get("message_id"):
            self._receipt = int(str(record.args["message_id"]))

    async def alert(self, message: str, *, level: str = "warning") -> bool:
        self._receipt = None
        ok = await alert_routing.alert_admin(message, level=level)
        self.sent.append((message, self._receipt))
        stamp = datetime.now(timezone.utc).strftime("%H:%M:%SZ")
        print(f"  {stamp} telegram message_id={self._receipt} | {message}", flush=True)
        return ok


async def run(
    phone: Phone, url: str, symbols: list[str], real_sessions: Any | None,
) -> list[str]:
    """Run the drill. Returns what went wrong, empty when nothing did."""
    wrong: list[str] = []

    async def alert(message: str, *, level: str = "warning") -> bool:
        return await phone.alert(f"DRILL, nothing is wrong. {message}", level=level)

    async def no_record(*a: Any, **k: Any) -> None: ...

    def check(why: str, good: bool, got: object) -> None:
        print(f"{'PASS' if good else 'FAIL'}  {why}", flush=True)
        if not good:
            wrong.append(f"{why}: got {got}")

    async def tick(sessions: Any, detect: Any, expect: str | None, why: str) -> None:
        before = len(phone.sent)
        runner._DETECTORS = (("C7_mtf_health", detect),)
        counts = await runner.run_one_tick(sessions)
        new = phone.sent[before:]
        good = (
            not new if expect is None
            else len(new) == 1 and expect in new[0][0] and new[0][1] is not None
        )
        check(why, good, (counts, new))

    runner.alert_admin = alert  # type: ignore[assignment]
    runner.record_finding = no_record  # type: ignore[assignment]
    detect = c7.detect_mtf_health
    bars = Bars()
    await bars.add([])

    if real_sessions is not None:
        lane, c7.live_lane_timeframe = c7.live_lane_timeframe, lambda: "1h"
        await tick(
            real_sessions, partial(detect, now=REAL_OUTAGE), "read only 0%",
            "the real December outage, from the real table",
        )
        c7.live_lane_timeframe = lane
        c7.reset_for_tests()

    await break_client(3, url)
    await tick(bars.sessions, detect, "3 times", "client broken 3 times")
    await tick(bars.sessions, detect, None, "no repeat while it is no worse")
    await break_client(3, url)
    await tick(bars.sessions, detect, "6 times", "client broken 3 more times")

    ok, dead = symbols[:READ_OK], symbols[READ_OK:READ_OK + READ_DEAD]
    votes = await read_votes(ok)
    check("reads work before anything is broken", share_read(votes) > 0.9, votes)
    await bars.add(votes)
    await lose_every_connection(mtf.get_rate_client(), url)
    votes = await read_votes(dead)
    check("reads fail once the client is broken", share_read(votes) == 0, votes)
    await bars.add(votes)
    await tick(bars.sessions, detect, "read only", "a third of the reads lost")
    await tick(bars.sessions, detect, None, "no repeat while it is no worse")
    await lose_every_connection(mtf.get_rate_client(), url)
    await bars.add(await read_votes(symbols[:READ_DEAD_MORE]))
    await tick(bars.sessions, detect, "read only", "most of the reads lost")

    while _held:
        await _held.pop().aclose()
    return wrong


async def main() -> int:
    from app.db.session import get_session_factory
    from app.shadow.cohort_cache import refresh_futures_only_cache

    logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs the bot token
    async with httpx.AsyncClient(timeout=20) as http:
        await refresh_futures_only_cache(http)
    sessions = get_session_factory()
    async with sessions() as s:
        live = (await s.execute(sa.text(
            "SELECT DISTINCT replace(symbol, '/', '') AS symbol FROM predictions WHERE timeframe = :tf "
            "AND ts > now() - interval '1 hour' ORDER BY symbol"
        ), {"tf": c7.live_lane_timeframe()})).scalars().all()
    symbols = [x for x in live if mtf._resolve_symbol_url(x)]
    print(f"{len(symbols)} live pairs, lane {c7.live_lane_timeframe()}")

    phone = Phone()
    await phone.alert(
        "DRILL starting: the next 5 messages test the multi-timeframe alarm. "
        "Nothing is wrong with the bot.", level="critical",
    )
    wrong = await run(phone, BINANCE, symbols, sessions)
    await phone.alert(
        "DRILL over: you should have had 5 messages since the one that "
        "said it was starting.", level="critical",
    )
    undelivered = [m for m, receipt in phone.sent if receipt is None]
    for w in wrong:
        print("WRONG:", w)
    print(f"{len(phone.sent) - len(undelivered)} of {len(phone.sent)} messages "
          f"have a Telegram receipt; {len(wrong)} steps wrong")
    return 1 if wrong or undelivered else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
