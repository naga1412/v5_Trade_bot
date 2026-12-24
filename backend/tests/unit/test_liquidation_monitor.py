"""SP-8 Phase J — liquidation monitor tests."""
from __future__ import annotations


import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.exchanges.binance_live import BinanceLiveClient
from app.trading.execution.liquidation_monitor import (
    OpenPosition,
    _list_open_positions,
    _write_liquidation_buffer_close,
    evaluate_position,
)


@pytest.fixture(autouse=True)
def _fresh_pager_state():
    from app.trading.execution import liquidation_monitor as lm
    lm._error_paged.clear()
    yield
    lm._error_paged.clear()


def _pos(**overrides) -> OpenPosition:
    base = dict(
        trade_id=42, user_id=1,
        symbol="BTC/USDT", direction="LONG",
        entry_price=80_000.0, stop_loss_price=78_400.0,
        position_value_usdt=800_000.0,
    )
    base.update(overrides)
    return OpenPosition(**base)


def _exchange(
    *, mark: float | None, entry: float = 80_000.0, liq: float = 72_000.0,
    amt: float = 0.05, close_status: int = 200, flat: bool = False,
    closes: list[str] | None = None,
) -> BinanceLiveClient:
    """A Binance whose positionRisk row looks like the real one.

    Binance's ``entryPrice`` is where the position was opened and does not
    move. ``markPrice`` is the price now. The old tests moved
    ``entryPrice`` instead, which Binance never does, so they passed while
    the monitor could not trip.
    """
    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/positionRisk" in url:
            row = {
                "symbol": "BTCUSDT", "positionAmt": "0" if flat else str(amt),
                "entryPrice": str(entry), "leverage": "10",
                "liquidationPrice": str(liq), "unRealizedProfit": "0",
            }
            if mark is not None:
                row["markPrice"] = str(mark)
            return httpx.Response(200, json=[row])
        if "/order" in url:
            if closes is not None:
                closes.append(req.url.params.get("side") or "")
            if close_status != 200:
                return httpx.Response(close_status, json={"msg": "rejected"})
            return httpx.Response(200, json={
                "orderId": 999, "symbol": "BTCUSDT", "side": "SELL",
                "executedQty": str(amt), "avgPrice": "72390.5",
                "status": "FILLED",
            })
        return httpx.Response(404)

    return BinanceLiveClient(
        api_key="k", api_secret="s",
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def _evaluate(client: BinanceLiveClient, **pos) -> tuple[object, list[str]]:
    said: list[str] = []

    async def notify(msg: str) -> bool:
        said.append(msg)
        return True

    try:
        out = await evaluate_position(pos=_pos(**pos), binance=client, notify=notify)
    finally:
        await client.aclose()
    return out, said


# ---- The price moving toward liquidation --------------------------------


@pytest.mark.asyncio
async def test_healthy_position_returns_ok() -> None:
    out, said = await _evaluate(_exchange(mark=79_000))  # buffer 87.5%
    assert out.action == "ok"
    assert said == []


@pytest.mark.asyncio
async def test_no_position_on_binance_returns_ok_with_note() -> None:
    out, _ = await _evaluate(_exchange(mark=79_000, flat=True))
    assert out.action == "ok"
    assert "no longer open" in out.detail


@pytest.mark.asyncio
async def test_alerts_when_the_mark_price_nears_liquidation() -> None:
    """Entry $80k, liquidation $72k: $8k of room. Mark $75k leaves $3k,
    37.5% < 50%, above the 10% auto-close."""
    out, said = await _evaluate(_exchange(mark=75_000))
    assert out.action == "alert"
    assert len(said) == 1 and "liq-near" in said[0] and "37.5%" in said[0]


@pytest.mark.asyncio
async def test_auto_closes_when_the_mark_price_is_within_ten_percent() -> None:
    """Mark $72.4k leaves $400 of $8k: 5%."""
    closes: list[str] = []
    out, said = await _evaluate(_exchange(mark=72_400, closes=closes))
    assert out.action == "auto_closed"
    assert closes == ["SELL"]
    assert any("AUTO-CLOSED" in m and "5.0%" in m for m in said)
    # the close's own fill, not a price from before it
    assert out.exit_price == pytest.approx(72_390.5)


@pytest.mark.asyncio
async def test_a_short_nearing_liquidation_from_below_alerts() -> None:
    """SHORT entry $80k, liquidation $88k; mark $85k leaves $3k of $8k."""
    out, _ = await _evaluate(
        _exchange(mark=85_000, liq=88_000, amt=-0.05), direction="SHORT",
    )
    assert out.action == "alert"


@pytest.mark.asyncio
async def test_an_unread_mark_price_is_an_error_not_a_healthy_buffer() -> None:
    out, _ = await _evaluate(_exchange(mark=None))
    assert out.action == "error"
    assert "mark price" in out.detail


@pytest.mark.asyncio
async def test_a_failed_auto_close_is_an_error() -> None:
    out, _ = await _evaluate(_exchange(mark=72_400, close_status=400))
    assert out.action == "error"
    assert "auto-close failed" in out.detail


@pytest.mark.asyncio
async def test_binance_error_returns_error_outcome() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"msg": "service unavailable"})
    client = BinanceLiveClient(
        api_key="k", api_secret="s",
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    out, _ = await _evaluate(client)
    assert out.action == "error"


# ---- The loop: an error reaches the operator ----------------------------


class _Stop(Exception):
    pass


async def _run_loop(monkeypatch, exchange_for_tick, *, ticks: int, notify=None,
                    positions=None, now=None):
    """Run the real loop for `ticks` ticks over one open position."""
    from app.trading.execution import liquidation_monitor as lm

    beats: list[tuple[str, dict]] = []

    async def fake_beat(_sf, name, *, status, details):
        beats.append((status, details))

    async def fake_list(_session):
        return positions if positions is not None else [_pos()]

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    n = {"tick": 0}

    async def sleep(_s):
        if n["tick"] >= ticks:
            raise _Stop
        n["tick"] += 1
        if now is not None:
            monkeypatch.setattr(lm, "_now", lambda: now(n["tick"]))

    monkeypatch.setattr(lm, "record_heartbeat", fake_beat)
    monkeypatch.setattr(lm, "_list_open_positions", fake_list)
    with pytest.raises(_Stop):
        await lm.run_liquidation_monitor_loop(
            session_factory=lambda: _Sess(),
            binance_factory=lambda: exchange_for_tick(n["tick"]),
            notify=notify, _sleep=sleep,
        )
    return beats


@pytest.mark.asyncio
async def test_an_error_pages_and_the_heartbeat_says_error(monkeypatch) -> None:
    said: list[str] = []

    async def notify(msg: str) -> bool:
        said.append(msg)
        return True

    beats = await _run_loop(
        monkeypatch, lambda _t: _exchange(mark=None), ticks=1, notify=notify,
    )
    assert len(said) == 1
    assert "CANNOT PROTECT" in said[0] and "BTC/USDT" in said[0]
    assert beats[-1][0] == "error"
    assert beats[-1][1]["errors"]


@pytest.mark.asyncio
async def test_a_check_that_raises_pages_too(monkeypatch) -> None:
    """A network error is not a BinanceLiveError; it must not vanish either."""
    said: list[str] = []

    async def notify(msg: str) -> bool:
        said.append(msg)
        return True

    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    def exchange(_t):
        return BinanceLiveClient(
            api_key="k", api_secret="s",
            http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    beats = await _run_loop(monkeypatch, exchange, ticks=1, notify=notify)
    assert len(said) == 1 and "CANNOT PROTECT" in said[0] and "no route" in said[0]
    assert beats[-1][0] == "error"


@pytest.mark.asyncio
async def test_a_tick_that_fails_outright_pages(monkeypatch) -> None:
    from app.trading.execution import liquidation_monitor as lm
    said: list[str] = []

    async def notify(msg: str) -> bool:
        said.append(msg)
        return True

    async def db_down(_session):
        raise RuntimeError("database unreachable")

    beats: list[tuple[str, dict]] = []

    async def fake_beat(_sf, name, *, status, details):
        beats.append((status, details))

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    n = {"t": 0}

    async def sleep(_s):
        n["t"] += 1
        if n["t"] > 1:
            raise _Stop

    monkeypatch.setattr(lm, "record_heartbeat", fake_beat)
    monkeypatch.setattr(lm, "_list_open_positions", db_down)
    with pytest.raises(_Stop):
        await lm.run_liquidation_monitor_loop(
            session_factory=lambda: _Sess(), binance_factory=lambda: None,
            notify=notify, _sleep=sleep,
        )
    assert len(said) == 1 and "FAILED its check" in said[0]
    assert beats == [("error", {"error": "database unreachable"})]


@pytest.mark.asyncio
async def test_an_error_that_lasts_pages_again_every_ten_minutes(monkeypatch) -> None:
    from datetime import timedelta
    t0 = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
    said: list[str] = []

    async def notify(msg: str) -> bool:
        said.append(msg)
        return True

    # ticks every 30s: 0s, 30s, ... 600s is tick 21
    await _run_loop(
        monkeypatch, lambda _t: _exchange(mark=None), ticks=22, notify=notify,
        now=lambda tick: t0 + timedelta(seconds=30 * (tick - 1)),
    )
    assert len(said) == 2


@pytest.mark.asyncio
async def test_recovery_clears_it_so_the_next_error_pages_at_once(monkeypatch) -> None:
    said: list[str] = []

    async def notify(msg: str) -> bool:
        said.append(msg)
        return True

    marks = {1: None, 2: 79_000, 3: None}
    await _run_loop(
        monkeypatch, lambda t: _exchange(mark=marks[t]), ticks=3, notify=notify,
    )
    assert sum("CANNOT PROTECT" in m for m in said) == 2


@pytest.mark.asyncio
async def test_a_trip_reaches_telegram_when_nobody_wired_a_notifier(monkeypatch) -> None:
    """main.py started the monitor with no notifier, so a trip only logged."""
    from app.ops import alert_routing

    sent: list[tuple[str, str]] = []

    async def fake_alert(message: str, *, level: str = "warning") -> bool:
        sent.append((level, message))
        return True

    monkeypatch.setattr(alert_routing, "alert_admin", fake_alert)
    await _run_loop(monkeypatch, lambda _t: _exchange(mark=75_000), ticks=1)
    assert [lvl for lvl, _ in sent] == ["critical"]
    assert "liq-near" in sent[0][1]


@pytest.mark.asyncio
async def test_an_undelivered_page_is_logged_as_an_error(monkeypatch, caplog) -> None:
    async def notify(msg: str) -> bool:
        return False

    with caplog.at_level("ERROR"):
        await _run_loop(
            monkeypatch, lambda _t: _exchange(mark=75_000), ticks=1, notify=notify,
        )
    assert any("NOT delivered" in r.getMessage() for r in caplog.records)


# ---- Drill: the running loop, a simulated approach, the real pager -------


@pytest.mark.asyncio
async def test_the_drill_walks_a_price_to_liquidation(monkeypatch, tmp_path) -> None:
    from app.trading.execution import liquidation_monitor as lm

    drill = tmp_path / "drill_liquidation"
    drill.touch()
    monkeypatch.setattr(lm, "DRILL_FILE", drill)
    said: list[str] = []

    async def notify(msg: str) -> bool:
        said.append(msg)
        return True

    def no_binance(_t):
        raise AssertionError("the drill must never build a real Binance client")

    await _run_loop(monkeypatch, no_binance, ticks=1, notify=notify, positions=[])
    assert not drill.exists()
    assert all(m.startswith("DRILL. ") for m in said)
    assert [m.split()[1] for m in said] == ["⚠️", "🔥", "🚨"]
    assert "37.5%" in said[0] and "5.0%" in said[1] and "auto-close failed" in said[2]


@pytest.mark.asyncio
async def test_the_drill_steps_are_what_it_meant_to_create() -> None:
    from app.trading.execution import liquidation_monitor as lm

    async def notify(msg: str) -> bool:
        return True

    steps = await lm.run_drill(notify)
    assert [(round(s.buffer, 4), s.outcome.action) for s in steps] == [
        (0.875, "ok"), (0.375, "alert"), (0.05, "auto_closed"), (0.05, "error"),
    ]


# ---- Regression: May-bug legacy rows must NOT be polled -----------------


@pytest.mark.asyncio
async def test_list_open_positions_skips_may_bug_legacy_rows() -> None:
    """Rows shaped like id=7 (WLD/USDT) / id=9 (BTC/USDT) on 2026-07-22
    have status='closed' AND closed_at NULL AND exit_reason NULL. The old
    `closed_at IS NULL` predicate would sweep them into the monitor and
    thrash on stale entry_price. `status='open'` skips them cleanly.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(sa.text(
            "CREATE TABLE live_trades ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id INTEGER, symbol TEXT, direction TEXT, "
            "entry_price REAL, stop_loss REAL, mtf_agreement INTEGER, "
            "position_value_usdt REAL, "
            "closed_at TEXT, status TEXT, exit_reason TEXT)"
        ))
        # Two legacy rows (May-bug shape) + one real open position.
        await conn.execute(sa.text(
            "INSERT INTO live_trades "
            "(user_id, symbol, direction, entry_price, stop_loss, "
            " position_value_usdt, closed_at, status, exit_reason) "
            "VALUES (1, 'BTC/USDT', 'LONG', 75881.8, 74000, 200.0, NULL, 'closed', NULL), "
            "       (1, 'WLD/USDT', 'LONG', 0.39, 0.36, 250.0, NULL, 'closed', NULL), "
            "       (1, 'ETH/USDT', 'LONG', 3500, 3400, 700.0, NULL, 'open', NULL)"
        ))
    async with AsyncSession(engine) as s:
        positions = await _list_open_positions(s)
    assert len(positions) == 1, (
        f"expected 1 real open position, got {len(positions)}: "
        f"{[p.symbol for p in positions]}"
    )
    assert positions[0].symbol == "ETH/USDT"


# ---- TIER 1 (defect sweep 2026-08-06): pnl_usdt/pnl_pct write path ------


from datetime import datetime, timezone  # noqa: E402

from app.config import get_settings  # noqa: E402


@pytest.mark.asyncio
async def test_write_liquidation_buffer_close_writes_pnl() -> None:
    """A liquidation-buffer auto-close must also land with non-null
    pnl_usdt AND pnl_pct — this is the second of the two live_trades close
    paths that never wrote them (the other is live_exit_monitor)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(sa.text(
            "CREATE TABLE live_trades ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id INTEGER, symbol TEXT, direction TEXT, "
            "entry_price REAL, stop_loss REAL, position_value_usdt REAL, "
            "mtf_agreement INTEGER, exit_reason TEXT, exit_price REAL, "
            "pnl_usdt REAL, pnl_pct REAL, closed_at TEXT, status TEXT)"
        ))
        await conn.execute(sa.text(
            "CREATE TABLE live_cooldowns ("
            "user_id INTEGER NOT NULL, symbol TEXT NOT NULL, "
            "cooldown_until TEXT NOT NULL, last_exit_reason TEXT NOT NULL, "
            "last_mtf_agreement INTEGER, updated_at TEXT NOT NULL, "
            "PRIMARY KEY (user_id, symbol))"
        ))
        await conn.execute(sa.text(
            "INSERT INTO live_trades "
            "(id, user_id, symbol, direction, entry_price, stop_loss, "
            " position_value_usdt, mtf_agreement, status) "
            "VALUES (1, 1, 'BTC/USDT', 'LONG', 80000.0, 78400.0, "
            "        800000.0, 5, 'open')"
        ))

    pos = _pos(trade_id=1, entry_price=80_000.0, position_value_usdt=800_000.0)

    async with AsyncSession(engine) as session:
        await _write_liquidation_buffer_close(
            session, pos=pos, exit_price=72_500.0,
            settings=get_settings(), now=datetime(2026, 8, 7, tzinfo=timezone.utc),
        )
        await session.commit()

    async with AsyncSession(engine) as session:
        row = (await session.execute(sa.text(
            "SELECT pnl_usdt, pnl_pct, exit_price FROM live_trades WHERE id = 1"
        ))).first()
        assert row.exit_price == pytest.approx(72_500.0)
        assert row.pnl_usdt is not None
        assert row.pnl_pct is not None
        # LONG, entry=80000 -> exit=72500, position_value=800000: -9.375%
        assert row.pnl_pct == pytest.approx(-9.375)
        assert row.pnl_usdt == pytest.approx(-75_000.0)
