"""The alarm drill, on a real httpx pool and a real HTTP "Telegram".

Nothing between the broken pool and the message arriving is mocked, except that
Binance and Telegram are both servers on this machine. scripts/healer_c7_selftest.py
is the same drill against the real ones.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.core.scoring import mtf_confluence as mtf
from app.healer import mtf_health_detector as c7
from app.healer import runner
from app.ops import alert_routing
from scripts import healer_c7_selftest as drill

KLINES = json.dumps([
    [i, 100 + i, 101 + i, 99 + i, 100.5 + i, 10, i + 1] for i in range(200)
])


class Server:
    """Answers GETs with klines, and collects what is POSTed as Telegram would."""

    def __init__(self) -> None:
        self.received: list[str] = []
        self.telegram_up = self.receipts = True
        self.klines_up = True
        self._open: set[asyncio.Task] = set()

    async def __aenter__(self) -> Server:
        self._s = await asyncio.start_server(self._handle, "127.0.0.1", 0, backlog=512)
        self.url = f"http://127.0.0.1:{self._s.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *_) -> None:
        self._s.close()
        for t in self._open:
            t.cancel()
        await asyncio.gather(*self._open, return_exceptions=True)

    async def _handle(self, r, w) -> None:
        self._open.add(asyncio.current_task())
        try:
            while line := await r.readline():
                length = 0
                while (h := await r.readline()) not in (b"\r\n", b""):
                    if h.lower().startswith(b"content-length:"):
                        length = int(h.split(b":")[1])
                status, body = (200, KLINES) if self.klines_up else (400, "{}")
                if line.startswith(b"POST"):
                    text = json.loads(await r.readexactly(length))["text"]
                    if self.telegram_up:
                        self.received.append(text)
                        receipt = {"message_id": 700 + len(self.received)}
                        body = json.dumps({
                            "ok": True, "result": receipt if self.receipts else {}})
                    else:
                        status, body = 502, "{}"
                w.write(f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n"
                        f"Content-Length: {len(body)}\r\n\r\n{body}".encode())
                await w.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            w.close()


@pytest.fixture
async def world(monkeypatch):
    def reset():
        c7.reset_for_tests()
        runner.reset_for_tests()
        mtf._reset_rate_client_for_tests()
        mtf._KLINE_CACHE.clear()

    for name in ("alert_admin", "record_finding", "_DETECTORS"):
        monkeypatch.setattr(runner, name, getattr(runner, name))
    monkeypatch.setattr(mtf, "TF_FETCH_TIMEOUT_S", 0.5)
    monkeypatch.setattr(c7, "live_lane_timeframe", lambda: "15m")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    reset()
    async with Server() as s:
        monkeypatch.setattr(alert_routing, "_TELEGRAM_API_BASE", s.url)
        monkeypatch.setattr(mtf, "_resolve_symbol_url", lambda *_: s.url)
        yield s
        while drill._held:
            await drill._held.pop().aclose()
    reset()


@pytest.mark.asyncio
async def test_every_induced_failure_arrives_and_arrives_again_when_worse(world):
    symbols = [f"S{i}USDT" for i in range(40)]
    wrong = await drill.run(drill.Phone(), world.url, symbols, None)
    assert wrong == []
    heard = [m.split("mtf_health: ")[1] for m in world.received]
    assert [h.split("read only ")[1][:3] if "read only" in h
            else h.split("client ")[1][:7] for h in heard] == [
        "3 times", "6 times", "59%", "37%",
    ]


@pytest.mark.asyncio
async def test_an_alarm_raised_while_telegram_is_down_arrives_when_it_is_back(world):
    runner._DETECTORS = (("C7", c7.detect_mtf_health),)
    bars = drill.Bars()
    await bars.add([])
    await drill.break_client(3, world.url)
    world.telegram_up = False
    await runner.run_one_tick(bars.sessions)
    assert world.received == []
    world.telegram_up = True
    await runner.run_one_tick(bars.sessions)
    assert len(world.received) == 1 and "3 times" in world.received[0]


@pytest.mark.asyncio
async def test_a_drill_with_no_receipt_from_telegram_fails(world):
    """Sent is not arrived: Telegram's own message id is the evidence."""
    world.receipts = False
    symbols = [f"S{i}USDT" for i in range(40)]
    assert await drill.run(drill.Phone(), world.url, symbols, None)


@pytest.mark.asyncio
async def test_a_drill_whose_reads_never_worked_fails(world, monkeypatch):
    """Its first run on prod asked Binance for AAVE/USDT, and did not notice."""
    async def skip(*_) -> None: ...

    monkeypatch.setattr(drill, "break_client", skip)
    world.klines_up = False
    symbols = [f"S{i}USDT" for i in range(40)]
    wrong = await drill.run(drill.Phone(), world.url, symbols, None)
    assert any("reads work" in w for w in wrong)
