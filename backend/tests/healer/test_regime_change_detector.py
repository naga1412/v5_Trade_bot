"""C8: tell the operator when the regime gate changes state, and stays changed.

The score bar was chosen for a bear market, where the gate blocks most LONGs.
When it lifts, the same bar sends about twice the cards. The operator's choice
is to be told and decide again, not to have the bar move by itself.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.healer import lane_card_volume as volume
from app.healer import regime_change_detector as c8
from app.healer import runner

T0 = datetime(2026, 12, 12, 7, 0, tzinfo=timezone.utc)


@pytest.fixture
def world(monkeypatch):
    """What the detector sees: the live regime and the live settings."""
    w = SimpleNamespace(
        regime="bear",
        REGIME_GATE_ENABLED=True, LIVE_LANE_TIMEFRAME="15m",
        MIN_ENTRY_SCORE_LONG=0.48, MIN_ENTRY_SCORE_SHORT=0.48,
    )

    async def regime():
        return w.regime

    monkeypatch.setattr(c8, "get_cached_market_regime", regime)
    monkeypatch.setattr(c8, "get_settings", lambda: w)
    monkeypatch.setattr(volume, "CARDS_PER_WEEKDAY", {
        "bear": {0.46: 28.7, 0.48: 21.3},
        "neutral": {0.48: 41.4, 0.50: 33.0, 0.52: 26.1, 0.54: 20.2},
        "bull": {0.48: 60.0, 0.50: 50.0},
    })
    return w


async def _db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(sa.text(
            "CREATE TABLE healer_findings (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "detector_name TEXT, detected_at TEXT DEFAULT CURRENT_TIMESTAMP, "
            "severity TEXT, summary TEXT, details TEXT)"
        ))
    return async_sessionmaker(engine, expire_on_commit=False)


async def _tick(db, at: datetime):
    """One healer tick: run the detector and store what it found, as the runner does."""
    found = await c8.detect_regime_change(db, now=at)
    async with db() as s:
        for f in found:
            await s.execute(
                sa.text("INSERT INTO healer_findings "
                        "(detector_name, detected_at, severity, summary, details) "
                        "VALUES (:d, :t, :s, :m, :p)"),
                {"d": f.detector_name, "t": at.isoformat(), "s": f.severity,
                 "m": f.summary, "p": json.dumps(f.details)},
            )
        await s.commit()
    return [f for f in found if f.severity == "critical"]


async def _live(db, world, *reads: str, start: datetime = T0):
    """Tick hourly through a run of daily regime reads; (hours, page) for each page."""
    out = []
    for h in range(24 * len(reads)):
        world.regime = reads[h // 24]
        out += [(h, f) for f in await _tick(db, start + timedelta(hours=h))]
    return out


# ---- when it speaks ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_steady_bear_market_is_quiet(world):
    assert await _live(await _db(), world, "bear", "bear", "bear", "bear") == []


@pytest.mark.asyncio
async def test_pages_48_hours_after_the_gate_lifts(world):
    pages = await _live(await _db(), world, "bear", "neutral", "neutral", "neutral")
    assert [h for h, _ in pages] == [24 + 48]


@pytest.mark.asyncio
async def test_a_one_day_blip_back_to_bear_restarts_the_clock(world):
    pages = await _live(
        await _db(), world,
        "bear", "neutral", "neutral", "bear", "neutral", "neutral", "neutral",
    )
    assert [h for h, _ in pages] == [4 * 24 + 48]


@pytest.mark.asyncio
async def test_neutral_then_bull_is_one_absence_from_bear(world):
    pages = await _live(await _db(), world, "bear", "neutral", "bull", "bull")
    assert [(h, f.details["regime"]) for h, f in pages] == [(24 + 48, "bull")]


@pytest.mark.asyncio
async def test_a_gate_that_lifted_before_this_was_deployed_still_pages(world):
    """No history: the last thing the operator decided under was a bear market."""
    pages = await _live(await _db(), world, "neutral", "neutral", "neutral")
    assert [h for h, _ in pages] == [48]


@pytest.mark.asyncio
async def test_pages_when_bear_comes_back_after_a_lift(world):
    db = await _db()
    await _live(db, world, "neutral", "neutral", "neutral")
    pages = await _live(db, world, "bear", "bear", "bear", start=T0 + timedelta(days=3))
    assert [(h, f.details["regime"]) for h, f in pages] == [(48, "bear")]


@pytest.mark.asyncio
async def test_a_further_move_after_a_page_waits_its_own_48_hours(world):
    db = await _db()
    await _live(db, world, "neutral", "neutral", "neutral")
    pages = await _live(db, world, "bull", "bull", "bull", start=T0 + timedelta(days=3))
    assert [(h, f.details["regime"]) for h, f in pages] == [(48, "bull")]


@pytest.mark.asyncio
async def test_repeats_daily_and_stops_after_three(world):
    pages = await _live(await _db(), world, *["neutral"] * 8)
    assert [h for h, _ in pages] == [48, 72, 96]


@pytest.mark.asyncio
async def test_a_reminder_says_how_long_it_has_really_been(world):
    pages = await _live(await _db(), world, "bear", *["neutral"] * 6)
    assert [f.summary.split(" out of bear for ")[1][:6] for _, f in pages] == [
        "2 days", "3 days", "4 days",
    ]


@pytest.mark.asyncio
async def test_stops_repeating_once_the_operator_moves_the_bar(world):
    db = await _db()
    await _live(db, world, "neutral", "neutral", "neutral")
    world.MIN_ENTRY_SCORE_LONG = world.MIN_ENTRY_SCORE_SHORT = 0.52
    assert await _live(db, world, "neutral", "neutral", start=T0 + timedelta(days=3)) == []


@pytest.mark.asyncio
async def test_no_reminder_on_a_day_the_market_has_flipped_back(world):
    db = await _db()
    await _live(db, world, "neutral", "neutral", "neutral")
    assert await _live(db, world, "bear", start=T0 + timedelta(days=3)) == []


@pytest.mark.asyncio
async def test_says_nothing_when_the_gate_is_off(world):
    world.REGIME_GATE_ENABLED = False
    assert await _live(await _db(), world, "neutral", "neutral", "neutral") == []


@pytest.mark.asyncio
async def test_an_unreadable_regime_is_not_a_change(world):
    db = await _db()
    await _tick(db, T0)
    world.regime = None
    assert await c8.detect_regime_change(db, now=T0 + timedelta(hours=1)) == []


@pytest.mark.asyncio
async def test_each_change_is_recorded_once(world):
    db = await _db()
    await _live(db, world, "bear", "bear", "neutral", "bear")
    async with db() as s:
        rows = (await s.execute(sa.text(
            "SELECT details FROM healer_findings WHERE severity='info' ORDER BY id"
        ))).scalars().all()
    assert [json.loads(r)["regime"] for r in rows] == ["bear", "neutral", "bear"]


# ---- what it says --------------------------------------------------------


async def _message(world, regime: str) -> str:
    """The page for a market that settles on `regime` after one day elsewhere."""
    other = "neutral" if regime == "bear" else "bear"
    db = await _db()
    if regime == "bear":
        await _live(db, world, *["neutral"] * 3)
        pages = await _live(db, world, *["bear"] * 3, start=T0 + timedelta(days=3))
    else:
        pages = await _live(db, world, other, *[regime] * 3)
    return pages[0][1].summary


@pytest.mark.asyncio
async def test_a_lift_says_what_the_current_bar_gives_and_which_bar_gives_25(world):
    m = await _message(world, "neutral")
    assert "0.48" in m and "41 cards" in m
    assert "0.52" in m and "26" in m


@pytest.mark.asyncio
@pytest.mark.parametrize(("regime", "says"), [
    ("neutral", "LONG cards are no longer blocked"),
    ("bull", "SHORT cards are now blocked"),
    ("bear", "LONG cards are now blocked"),
])
async def test_says_what_the_gate_now_does(world, regime: str, says: str):
    assert says in await _message(world, regime)


@pytest.mark.asyncio
async def test_does_not_name_a_bar_that_misses_25_by_a_lot(world):
    """The bull table stops at 50 cards a day; its best bar is not "about 25"."""
    m = await _message(world, "bull")
    assert "0.50" not in m
    assert "No bar" in m


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"LIVE_LANE_TIMEFRAME": "1h"},
    {"MIN_ENTRY_SCORE_SHORT": 0.50},
    {"MIN_ENTRY_SCORE_LONG": None, "MIN_ENTRY_SCORE_SHORT": None},
    {"MIN_ENTRY_SCORE_LONG": 0.70, "MIN_ENTRY_SCORE_SHORT": 0.70},
])
async def test_gives_no_estimate_it_has_not_measured(world, change: dict):
    for k, v in change.items():
        setattr(world, k, v)
    m = await _message(world, "neutral")
    assert "cards a weekday" not in m
    assert "no estimate" in m


# ---- wiring --------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_healer_stores_changes_and_sends_the_page(world, monkeypatch):
    """End to end through the real runner and the real healer_findings writer."""
    sent: list[tuple[str, str]] = []

    async def fake_alert(message: str, *, level: str = "warning") -> bool:
        sent.append((level, message))
        return True

    only = tuple(d for d in runner._DETECTORS if d[0].startswith("C8"))
    monkeypatch.setattr(runner, "_DETECTORS", only)
    monkeypatch.setattr(runner, "alert_admin", fake_alert)
    world.regime = "neutral"
    db = await _db()
    await runner.run_one_tick(db)
    assert sent == []
    async with db() as s:
        await s.execute(sa.text(
            "UPDATE healer_findings SET detected_at = datetime('now', '-48 hours')"
        ))
        await s.commit()
    await runner.run_one_tick(db)
    assert [level for level, _ in sent] == ["critical"]


def test_the_shipped_table_covers_the_bar_in_use_in_every_regime():
    for regime in ("bear", "neutral", "bull"):
        table = volume.CARDS_PER_WEEKDAY[regime]
        assert 0.48 in table
        cards = [table[b] for b in sorted(table)]
        assert cards == sorted(cards, reverse=True)
        assert volume.bar_for(regime) is not None
