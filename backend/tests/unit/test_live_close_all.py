"""The emergency close-all: it must reach every open pair, and fail loudly.

It covered BTCUSDT and ETHUSDT only, and ended ``return 0 if closed >= 0``,
which is always 0. Success is now the goal state, read back: nothing open.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.exchanges.binance_live import BinanceLiveError, OrderResult, PositionState

_TOOL = Path(__file__).resolve().parents[3] / "tools" / "test_trade_live_close_all.py"
_spec = importlib.util.spec_from_file_location("live_close_all", _TOOL)
assert _spec is not None and _spec.loader is not None
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)


def _p(symbol: str, amt: float) -> PositionState:
    return PositionState(
        symbol=symbol, position_amt=amt, entry_price=1.0, leverage=5,
        liquidation_price=0.5, unrealized_pnl=0.0, mark_price=1.0,
    )


class FakeExchange:
    def __init__(self, open_: list[PositionState], *, refuse: set[str] = frozenset(),
                 ignore: set[str] = frozenset(), list_fails: int = 0) -> None:
        self.open = {p.symbol: p for p in open_}
        self.refuse, self.ignore = set(refuse), set(ignore)
        self.list_fails = list_fails
        self.closed: list[str] = []

    async def list_open_positions(self) -> list[PositionState]:
        if self.list_fails:
            self.list_fails -= 1
            raise BinanceLiveError("positionRisk(all) 503: busy")
        return list(self.open.values())

    async def close_position(self, *, symbol: str) -> OrderResult:
        if symbol in self.refuse:
            raise BinanceLiveError(f"close_position({symbol}) 400: rejected")
        self.closed.append(symbol)
        if symbol not in self.ignore:  # accepted but did not fill
            self.open.pop(symbol)
        return OrderResult(binance_order_id="1", symbol=symbol, side="SELL",
                           qty=1.0, avg_fill_price=1.0, status="FILLED", raw={})


async def _run(ex: FakeExchange) -> tuple[int, str]:
    lines: list[str] = []
    rc = await tool.close_all(ex, out=lines.append)
    return rc, "\n".join(lines)


@pytest.mark.asyncio
async def test_closes_every_open_pair_not_just_btc_and_eth():
    ex = FakeExchange([_p("BTCUSDT", 0.01), _p("SOLUSDT", -3), _p("1000PEPEUSDT", 9e3)])
    rc, text = await _run(ex)
    assert rc == 0
    assert ex.closed == ["BTCUSDT", "SOLUSDT", "1000PEPEUSDT"]
    assert "OK: 3 closed, 0 still open" in text


@pytest.mark.asyncio
async def test_a_refused_close_fails_loudly_and_names_the_pair():
    """The refused pair comes first: the rest must still be closed."""
    ex = FakeExchange([_p("PUMPUSDT", 5e5), _p("BTCUSDT", 0.01)], refuse={"PUMPUSDT"})
    rc, text = await _run(ex)
    assert rc == 1
    assert ex.closed == ["BTCUSDT"]
    assert "FAILED: 1 still open: PUMPUSDT" in text
    assert "close refused: PUMPUSDT" in text


@pytest.mark.asyncio
async def test_a_close_that_was_accepted_but_left_the_position_open_fails():
    ex = FakeExchange([_p("SOLUSDT", -3)], ignore={"SOLUSDT"})
    rc, text = await _run(ex)
    assert rc == 1
    assert "FAILED: 1 still open: SOLUSDT" in text


@pytest.mark.asyncio
async def test_a_position_list_that_cannot_be_read_fails():
    rc, text = await _run(FakeExchange([_p("BTCUSDT", 0.01)], list_fails=1))
    assert rc == 1
    assert "FAILED: could not list open positions" in text


@pytest.mark.asyncio
async def test_a_read_back_that_cannot_be_read_fails():
    """Closed everything, then could not check: that is not success."""
    ex = FakeExchange([_p("BTCUSDT", 0.01)])
    real = ex.list_open_positions
    calls = {"n": 0}

    async def second_fails():
        calls["n"] += 1
        if calls["n"] == 2:
            raise BinanceLiveError("positionRisk(all) 503")
        return await real()

    ex.list_open_positions = second_fails  # type: ignore[method-assign]
    rc, text = await _run(ex)
    assert rc == 1
    assert "FAILED: could not read back" in text


@pytest.mark.asyncio
async def test_nothing_open_is_a_clean_pass():
    rc, text = await _run(FakeExchange([]))
    assert rc == 0
    assert "OK: 0 closed, 0 still open" in text


@pytest.mark.asyncio
async def test_the_failing_drill_fails_and_the_passing_drill_passes():
    """The drill runs the real close_all against made-up positions on three
    pairs, one of them beyond BTC and ETH, and checks it got what it set up."""
    lines: list[str] = []
    assert await tool.drill(fail=True, out=lines.append) == 1
    assert "DRILL precondition ok: 3 open (BTCUSDT, SOLUSDT, PUMPUSDT)" in lines
    assert "FAILED: 1 still open: PUMPUSDT" in "\n".join(lines)
    lines.clear()
    assert await tool.drill(fail=False, out=lines.append) == 0
    assert "OK: 3 closed, 0 still open" in "\n".join(lines)


@pytest.mark.asyncio
async def test_a_refused_close_on_a_position_already_gone_is_still_flat():
    """close_position refuses when the position closed in between (its TP
    hit). The goal is nothing open, and that is what the read-back says."""
    ex = FakeExchange([_p("SOLUSDT", -3)], refuse={"SOLUSDT"})
    real_close = ex.close_position

    async def gone_then_refused(*, symbol: str):
        ex.open.pop(symbol, None)
        return await real_close(symbol=symbol)

    ex.close_position = gone_then_refused  # type: ignore[method-assign]
    rc, text = await _run(ex)
    assert rc == 0
    assert "close refused on SOLUSDT, but the account reads back flat" in text


@pytest.mark.asyncio
async def test_a_drill_that_did_not_get_its_positions_says_so(monkeypatch):
    async def nothing(self):
        return []

    monkeypatch.setattr(tool._DrillExchange, "list_open_positions", nothing)
    lines: list[str] = []
    assert await tool.drill(fail=True, out=lines.append) == 2
    assert lines[0].startswith("DRILL precondition FAILED")
