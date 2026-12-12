"""The MTF connection pool must survive a candle close, and heal if it does not.

THE INCIDENT. Between 2026-11-10 and 2026-12-11 the MTF check went dead for
hours to days at a time: every klines fetch raised httpx.PoolTimeout until the
process restarted, and 221 of 1,025 cards went out unchecked.

THE MECHANISM, reproduced on prod's exact httpx 0.28.1 / httpcore 1.0.9. A
candle close fires 140-280 klines requests at a 20-connection pool, so most of
them queue inside the pool and some hit the pool timeout while queued. When one
times out just as the pool hands it a fresh connection, that connection stays
in the pool's list for ever: never connected, so never idle, never closed and
never expired. Twenty of those and the pool is full of nothing.

So the fix is to not queue inside the pool: at most as many requests in flight
as the pool has connections. And a PoolTimeout that happens anyway now means
the pool itself is broken, so it is thrown away.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
import pytest

from app.core.scoring import mtf_confluence as mtf
from app.data.ratelimit import RateLimitedClient, TokenBucket

_URL = "https://api.binance.com/api/v3/klines"


@pytest.fixture(autouse=True)
def _reset():
    mtf._reset_rate_client_for_tests()
    mtf._reset_fetch_failures_for_tests()
    mtf._KLINE_CACHE.clear()
    yield
    mtf._reset_rate_client_for_tests()
    mtf._reset_fetch_failures_for_tests()
    mtf._KLINE_CACHE.clear()


async def _slow_server(delay: float) -> tuple[asyncio.Server, str]:
    """A real loopback HTTP server: every reply takes `delay` seconds."""

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            while await r.readline():
                while (await r.readline()) not in (b"\r\n", b""):
                    pass
                await asyncio.sleep(delay)
                w.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        b"Content-Length: 2\r\n\r\n[]")
                await w.drain()
            w.close()
        except (ConnectionError, asyncio.CancelledError):
            pass

    server = await asyncio.start_server(handle, "127.0.0.1", 0, backlog=512)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}/klines"


@pytest.mark.asyncio
async def test_a_burst_far_bigger_than_the_pool_loses_no_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The incident's first step, on the production client and a real socket.

    200 requests at 0.15s over 20 connections is 1.5s of work against a 0.6s
    pool timeout, so a client that lets them queue inside the pool MUST lose
    some -- and every one it loses is a chance to leak a connection.
    """
    monkeypatch.setattr(mtf, "TF_FETCH_TIMEOUT_S", 0.6)
    server, url = await _slow_server(0.15)
    try:
        http = mtf.get_rate_client()
        got = await asyncio.gather(*[
            mtf._fetch_one_tf(http, f"S{i}USDT", tf, url=url)
            for i in range(50) for tf in ("5m", "15m", "1h", "4h")
        ])
    finally:
        await http.aclose()      # ends every keep-alive, so the server can stop
        server.close()
        await asyncio.sleep(0.05)
    lost = sum(1 for g in got if g is None)
    assert lost == 0, f"{lost} of 200 lost: {mtf.get_fetch_failure_detail()}"


class _Gate:
    """An httpx stand-in that records how many requests are in flight."""

    def __init__(self, fail_first: int = 0) -> None:
        self.now = self.peak = self.calls = 0
        self.fail_first = fail_first

    async def request(self, method: str, url: str, **_: Any) -> httpx.Response:
        self.calls += 1
        self.now += 1
        self.peak = max(self.peak, self.now)
        try:
            await asyncio.sleep(0.01)
            if self.calls <= self.fail_first:
                raise httpx.ReadTimeout("simulated")
            return httpx.Response(200, request=httpx.Request(method, url))
        finally:
            self.now -= 1


def _client(http: Any, **kw: Any) -> RateLimitedClient:
    return RateLimitedClient(
        exchange="x", http=http,
        buckets={"default": TokenBucket(capacity=1000, refill_per_sec=1000.0)},
        **kw,
    )


@pytest.mark.asyncio
async def test_max_concurrency_caps_the_requests_in_flight() -> None:
    gate = _Gate()
    client = _client(gate, max_concurrency=3)
    await asyncio.gather(*[client.request("GET", _URL) for _ in range(12)])
    assert (gate.calls, gate.peak) == (12, 3)


@pytest.mark.asyncio
async def test_without_max_concurrency_nothing_is_capped() -> None:
    """Every other adapter in the app shares this class and must not change."""
    gate = _Gate()
    client = _client(gate)
    await asyncio.gather(*[client.request("GET", _URL) for _ in range(12)])
    assert gate.peak == 12


@pytest.mark.asyncio
async def test_a_failed_request_gives_its_slot_back() -> None:
    """Otherwise the cap would become the wedge it exists to prevent."""
    gate = _Gate(fail_first=3)
    client = _client(gate, max_concurrency=1)
    for _ in range(3):
        with pytest.raises(httpx.ReadTimeout):
            await asyncio.wait_for(client.request("GET", _URL), timeout=1.0)
    r = await asyncio.wait_for(client.request("GET", _URL), timeout=1.0)
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_the_mtf_cap_is_exactly_the_pool_size() -> None:
    """Higher and requests queue inside the pool again; lower wastes it."""
    assert mtf.get_rate_client().max_concurrency == mtf._SHARED_POOL_MAX_CONNECTIONS


class _Raises:
    """Stands in for the wedged httpx client inside a RateLimitedClient."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def request(self, *_: Any, **__: Any) -> Any:
        raise self.exc


async def _fetch(client: Any) -> Any:
    return await mtf._fetch_one_tf(client, "BTCUSDT", "1h", url=_URL)


@pytest.mark.asyncio
async def test_a_pool_timeout_discards_the_client_so_the_next_call_rebuilds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    wedged = mtf.get_rate_client()
    wedged.http = _Raises(httpx.PoolTimeout("pool"))
    with caplog.at_level(logging.ERROR, logger=mtf.log.name):
        assert await _fetch(wedged) is None
    assert mtf.get_rate_client() is not wedged
    assert any("mtf_pool_rebuilt" in r.getMessage() for r in caplog.records), (
        "a rebuild nobody can see is how the wedge went unnoticed for a month"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [
    httpx.ConnectTimeout("c"), httpx.ReadTimeout("r"), httpx.ConnectError("e"),
])
async def test_any_other_failure_keeps_the_client(exc: Exception) -> None:
    """Those are Binance or the network, not our pool. Rebuilding on them
    would throw away 20 good connections at the worst moment."""
    client = mtf.get_rate_client()
    client.http = _Raises(exc)
    assert await _fetch(client) is None
    assert mtf.get_rate_client() is client


@pytest.mark.asyncio
async def test_a_late_pool_timeout_from_the_old_client_spares_the_new_one() -> None:
    """A wedge fails ~280 requests at once; only the first may discard."""
    old = mtf.get_rate_client()
    old.http = _Raises(httpx.PoolTimeout("pool"))
    await _fetch(old)
    new = mtf.get_rate_client()
    await _fetch(old)
    assert mtf.get_rate_client() is new


@pytest.mark.asyncio
async def test_the_refresh_loop_picks_up_a_rebuilt_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It runs for the life of the process, so a client it fetched once at
    start would be the wedged one for ever."""
    used: list[Any] = []

    async def fake_fetch(http: Any, *_: Any, **__: Any) -> None:
        used.append(http)
        if len(used) == 1:
            mtf._reset_rate_client_for_tests()     # what a discard does
        else:
            raise asyncio.CancelledError

    async def no_heartbeat(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(mtf, "_fetch_one_tf", fake_fetch)
    monkeypatch.setattr(mtf, "_entries_due_for_refresh",
                        lambda **_: [("BTCUSDT", "1h")])
    monkeypatch.setattr(mtf, "_resolve_urls_for_due", lambda _d: {"BTCUSDT": _URL})
    monkeypatch.setattr("app.ops.heartbeat.record_heartbeat", no_heartbeat)
    task = asyncio.create_task(mtf.run_mtf_cache_refresh_loop(None, interval_s=0))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if len(used) >= 2:
            break
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert len(used) >= 2, "the loop stopped after one tick"
    assert used[0] is not used[1]
