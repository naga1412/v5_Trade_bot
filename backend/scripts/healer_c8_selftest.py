"""Prove that the regime alert (healer C8) reaches the operator's phone.

The market can't be made to change on demand, so this replays two changes that
happened: Bitcoin leaving a bear market in July 2026, and entering this one in
November. Real daily candles, the real classifier, detector, healer tick and
Telegram chat. Only the clock is moved.

The July change must page after 48 hours and twice more while nobody acts on
it, then stop. A one-day return to bear must not page. The November change
must page again.

It runs in its own process and writes nothing to the database: the findings
the detector remembers are held in memory. Every message says it is a drill.

    docker compose exec -T backend python scripts/healer_c8_selftest.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402
import pandas as pd  # noqa: E402
import sqlalchemy as sa  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.core.regime import market_regime as mr  # noqa: E402
from app.healer import regime_change_detector as c8  # noqa: E402
from app.healer import runner  # noqa: E402
from scripts.healer_c7_selftest import Phone  # noqa: E402

HOUR = timedelta(hours=1)


def at(month: int, day: int) -> datetime:
    return datetime(2026, month, day, 7, tzinfo=timezone.utc)


# What to tick through, and the pages that must come out. Bear ended on 4 July
# and came back for one day on the 9th; this one began on 26 November.
SPANS = [(at(7, 1), at(7, 13)), (at(11, 24), at(11, 28))]
EXPECTED = [
    ("06 Jul 00Z", "neutral"), ("07 Jul 00Z", "neutral"), ("08 Jul 00Z", "neutral"),
    ("28 Nov 00Z", "bear"),
]


async def btc_candles(http: httpx.AsyncClient) -> pd.DataFrame:
    r = await http.get(mr.BINANCE_SPOT_KLINES, params={
        "symbol": mr.BTC_SYMBOL, "interval": mr.DAILY_INTERVAL, "limit": 1000,
    })
    r.raise_for_status()
    df = pd.DataFrame(
        [[x[0], *map(float, x[1:5])] for x in r.json()],
        columns=["ts", "open", "high", "low", "close"],
    )
    df["closes"] = pd.to_datetime(df["ts"], unit="ms", utc=True) + timedelta(days=1)
    return df


def regime_at(candles: pd.DataFrame, now: datetime) -> mr.Regime:
    """The regime production would have read, from the candles closed by then."""
    return mr.compute_market_regime(
        candles[candles["closes"] <= now].tail(mr.KLINE_LIMIT),
    )


async def run(phone: Phone, candles: pd.DataFrame) -> list[tuple[datetime, str]]:
    """Tick hourly through SPANS. Returns (when, regime) for each page."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine)
    async with engine.begin() as conn:
        await conn.execute(sa.text(
            "CREATE TABLE healer_findings (id INTEGER PRIMARY KEY, "
            "detector_name TEXT, detected_at TEXT, details TEXT)"
        ))
    now = SPANS[0][0]
    pages: list[tuple[datetime, str]] = []

    async def regime() -> mr.Regime:
        return regime_at(candles, now)

    async def detect(sf: Any) -> Any:
        return await c8.detect_regime_change(sf, now=now)

    async def record(sf: Any, *, detector_name: str, details: Any, **_: Any) -> None:
        async with sf() as s:
            await s.execute(
                sa.text("INSERT INTO healer_findings (detector_name, detected_at, "
                        "details) VALUES (:n, :t, :d)"),
                {"n": detector_name, "t": now.isoformat(), "d": json.dumps(details)},
            )
            await s.commit()

    async def alert(message: str, *, level: str = "warning") -> bool:
        pages.append((now, regime_at(candles, now)))
        return await phone.alert(
            f"DRILL, nothing is wrong. This is {now:%d %B} replayed. {message}",
            level=level,
        )

    c8.get_cached_market_regime = regime  # type: ignore[assignment]
    runner.record_finding = record  # type: ignore[assignment]
    runner.alert_admin = alert  # type: ignore[assignment]
    runner._DETECTORS = (("C8_regime_change", detect),)
    for start, end in SPANS:
        now = start
        while now < end:
            await runner.run_one_tick(sessions)
            now += HOUR
    return pages


async def main() -> int:
    logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs the bot token
    async with httpx.AsyncClient(timeout=20) as http:
        candles = await btc_candles(http)
    for start, end in SPANS:
        days = [start + timedelta(days=i) for i in range((end - start).days)]
        print(" ".join(f"{d:%d%b}={regime_at(candles, d)}" for d in days))

    phone = Phone()
    await phone.alert(
        "DRILL starting: the next 4 messages test the market regime alert, using "
        "July and November prices. Nothing has changed.", level="critical",
    )
    pages = await run(phone, candles)
    await phone.alert(
        "DRILL over: you should have had 4 messages since the one that said it "
        "was starting.", level="critical",
    )
    undelivered = [m for m, receipt in phone.sent if receipt is None]
    got = [(f"{t:%d %b %HZ}", regime) for t, regime in pages]
    print("pages:", got)
    print(f"{len(phone.sent) - len(undelivered)} of {len(phone.sent)} messages "
          f"have a Telegram receipt")
    if got != EXPECTED:
        print("WRONG: expected", EXPECTED)
    return 1 if got != EXPECTED or undelivered else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
