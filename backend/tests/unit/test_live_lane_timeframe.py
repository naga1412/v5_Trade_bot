"""LIVE_LANE_TIMEFRAME must move ALL THREE spawn sites, and the exclude with them.

The live lane is spawned from three places, and each used to decide its
timeframe on its own:

* keepalive spot fleet  -- ``KEEPALIVE_TIMEFRAME = "1h"``
* futures_poll fleet    -- ``FUTURES_POLL_TIMEFRAME = "1h"``
* BTC/USDT singleton    -- ``start_background_worker()`` with no args, so
  ``run_live_prediction``'s def-time ``timeframe="1h"`` default won

and the fleet's singleton exclude was the fixed tuple
``("BTC/USDT", "1h")``, matched against ``(pair, timeframe)``. Each test
below flips the lane the way the OPERATOR does -- the env var, read
through Settings -- and asserts on what the real spawn code computes.
Nothing downstream of the setting is patched to the answer.

Expected values are hand-derived from the rule each test names.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import ValidationError

from app.config import get_settings
from app.shadow.live_fleet_universe import LiveFleetEntry
from app.ws import futures_poll, keepalive, live_prediction


class _Stop(Exception):
    """Raised by a fake to end a supervisor loop once it has shown its hand."""


@pytest.fixture(autouse=True)
def _settings_cache_never_leaks():
    """Tears down AFTER monkeypatch restores the env, then clears the cache."""
    yield
    get_settings.cache_clear()


def _set_lane(monkeypatch: pytest.MonkeyPatch, tf: str | None) -> None:
    if tf is None:
        monkeypatch.delenv("LIVE_LANE_TIMEFRAME", raising=False)
    else:
        monkeypatch.setenv("LIVE_LANE_TIMEFRAME", tf)
    get_settings.cache_clear()


class _NullSession:
    async def __aenter__(self) -> _NullSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


def _null_session_factory() -> _NullSession:
    return _NullSession()


def _entry(symbol: str, cohort: str) -> LiveFleetEntry:
    return LiveFleetEntry(
        symbol=symbol, cohort=cohort,  # type: ignore[arg-type]
        qvol_24h=1e9, spread_bps=1.0, depth_0_5pct_usdt=1e6,
    )


async def _desired_keepalive_set(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """Run the REAL run_keepalive up to its first reconcile and return
    the desired set it computed. The fleet holds BTCUSDT and ETHUSDT as
    established_top20 -- BTC is the singleton's symbol."""

    async def fake_load(session: Any, *, cohort: str | None = None) -> list[LiveFleetEntry]:
        if cohort == "established_top20":
            return [_entry("BTCUSDT", "established_top20"),
                    _entry("ETHUSDT", "established_top20")]
        return []

    captured: dict[str, Any] = {}

    async def fake_refresh(children: Any, desired: list[tuple[str, str, str]], **_: Any) -> None:
        captured["desired"] = desired
        raise _Stop

    monkeypatch.setattr(keepalive, "load_live_fleet_universe", fake_load)
    monkeypatch.setattr(keepalive, "_refresh_children", fake_refresh)
    with pytest.raises(_Stop):
        await keepalive.run_keepalive(_null_session_factory)  # type: ignore[arg-type]
    return captured["desired"]


# ---- the setting itself ---------------------------------------------------


def test_default_lane_is_1h_so_merging_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset -> "1h". Today's lane, so the merge is inert until the flip."""
    _set_lane(monkeypatch, None)
    assert get_settings().LIVE_LANE_TIMEFRAME == "1h"


@pytest.mark.parametrize("bad", ["15M", "1H", "4h", "15min", ""])
def test_an_unmeasured_or_misspelled_VALUE_fails_the_boot(
    monkeypatch: pytest.MonkeyPatch, bad: str,
) -> None:
    """Only "1h" and "15m" have a measured lane. "15M" is the likeliest
    typo and must fail loudly rather than start a lane nobody costed.
    (A misspelled NAME cannot be caught here -- extra="ignore" -- which
    is why the flip is read back off the running object.)"""
    _set_lane(monkeypatch, bad)
    with pytest.raises(ValidationError):
        get_settings()


def test_15m_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_lane(monkeypatch, "15m")
    assert get_settings().LIVE_LANE_TIMEFRAME == "15m"


# ---- site 1: keepalive fleet, AND its singleton exclude --------------------


def test_keepalive_fleet_runs_on_the_configured_lane_and_STILL_excludes_btc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The defect this guards would have shipped silently.

    The old exclude was the fixed tuple ("BTC/USDT", "1h"), matched as
    ``(pair, timeframe) in exclude``. At 15m, ("BTC/USDT", "15m") is not
    in it, so the fleet would have spawned BTC beside the singleton --
    two writers on one (symbol, timeframe). Hand-derived at 15m: fleet
    {BTCUSDT, ETHUSDT}, BTC excluded -> exactly
    [("ETH/USDT", "15m", "established_top20")].
    """
    _set_lane(monkeypatch, "15m")
    desired = asyncio.run(_desired_keepalive_set(monkeypatch))
    assert desired == [("ETH/USDT", "15m", "established_top20")]


def test_keepalive_fleet_at_the_DEFAULT_lane_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same fleet, lane unset: exactly today's behaviour -- 1h, BTC excluded."""
    _set_lane(monkeypatch, None)
    desired = asyncio.run(_desired_keepalive_set(monkeypatch))
    assert desired == [("ETH/USDT", "1h", "established_top20")]


# ---- site 2: futures_poll fleet -------------------------------------------


def test_futures_poll_fleet_runs_on_the_configured_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_lane(monkeypatch, "15m")
    captured: dict[str, Any] = {}

    async def fake_desired(session_factory: Any, *, timeframe: str) -> list[tuple[str, str]]:
        captured["timeframe"] = timeframe
        raise _Stop

    monkeypatch.setattr(futures_poll, "_load_desired_futures_symbols", fake_desired)
    with pytest.raises(_Stop):
        asyncio.run(futures_poll.run_futures_poll(_null_session_factory))  # type: ignore[arg-type]
    assert captured["timeframe"] == "15m"


# ---- site 3: the BTC singleton --------------------------------------------


def test_the_SINGLETON_runs_on_the_configured_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    """The third site -- the one no constant named.

    start_background_worker() used to call run_live_prediction() with no
    arguments, so the def-time "1h" default decided the singleton's lane.
    Flipping the two fleet constants would have left BTC on 1h.
    """
    _set_lane(monkeypatch, "15m")
    captured: dict[str, Any] = {}

    async def fake_run(*args: Any, **kwargs: Any) -> None:
        captured["args"], captured["kwargs"] = args, kwargs

    monkeypatch.setattr(live_prediction, "run_live_prediction", fake_run)

    async def go() -> None:
        await live_prediction.start_background_worker()

    asyncio.run(go())
    assert captured["args"] == ("BTC/USDT", "15m")
    assert captured["kwargs"] == {}
