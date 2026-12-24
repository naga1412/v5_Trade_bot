"""C7: page the operator when the MTF check is losing its data.

A card whose timeframes could not be read is withheld, and a withheld card
looks like a quiet market. These are the two conditions that cause it: the
client being replaced over and over, and votes missing for any other reason.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.scoring import mtf_confluence as mtf
from app.healer import mtf_health_detector as c7
from app.healer import runner

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
ALL = dict.fromkeys(mtf.TIMEFRAMES, 0)


@pytest.fixture(autouse=True)
def _reset():
    c7.reset_for_tests()
    mtf._reset_rate_client_for_tests()
    yield
    c7.reset_for_tests()
    mtf._reset_rate_client_for_tests()


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    s = SimpleNamespace(MTF_UNREAD_BLOCKS=True)
    monkeypatch.setattr(c7, "get_settings", lambda: s)
    monkeypatch.setattr(c7, "live_lane_timeframe", lambda: "15m")
    return s


async def _db(rows: list[tuple[str, datetime, dict | None]]):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(sa.text(
            "CREATE TABLE predictions (id INTEGER PRIMARY KEY, timeframe TEXT, "
            "ts TEXT, mtf_directions_json TEXT)"
        ))
        for tf, ts, votes in rows:
            await conn.execute(
                sa.text("INSERT INTO predictions (timeframe, ts, mtf_directions_json) "
                        "VALUES (:tf, :ts, :v)"),
                {"tf": tf, "ts": ts, "v": None if votes is None else json.dumps(votes)},
            )
    return async_sessionmaker(engine, expire_on_commit=False)


def _rows(n: int, read: int, *, tf: str = "15m", age: timedelta = timedelta(hours=1)):
    """n bars, each with `read` of the six timeframes read."""
    votes = {t: 0 for t in mtf.TIMEFRAMES[:read]}
    return [(tf, NOW - age, votes)] * n


def _break_client(times: int = 1) -> None:
    """Wedge the MTF client `times` times, the way a PoolTimeout does."""
    async def go() -> None:
        for _ in range(times):
            mtf._discard_rate_client(mtf.get_rate_client())

    asyncio.run(go())


# ---- coverage ------------------------------------------------------------


@pytest.mark.asyncio
async def test_pages_when_half_the_data_is_unread():
    found = await c7.detect_mtf_health(await _db(_rows(100, 3)), now=NOW)
    assert [f.severity for f in found] == ["critical"]
    assert "50%" in found[0].summary


@pytest.mark.asyncio
async def test_full_coverage_is_quiet():
    assert await c7.detect_mtf_health(await _db(_rows(100, 6)), now=NOW) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("unread_rows", "pages"), [(5, False), (6, True)])
async def test_floor_on_15m_is_95_percent(unread_rows: int, pages: bool):
    """Of 100 bars, 5 wholly unread is 95% read: at the floor, not under it."""
    rows = _rows(100 - unread_rows, 6) + _rows(unread_rows, 0)
    assert bool(await c7.detect_mtf_health(await _db(rows), now=NOW)) is pages


@pytest.mark.asyncio
@pytest.mark.parametrize(("unread_rows", "pages"), [(22, False), (23, True)])
async def test_floor_on_1h_is_still_78_percent(monkeypatch, unread_rows: int, pages: bool):
    """1h keeps the floor measured on 1h; nothing measured since says otherwise."""
    monkeypatch.setattr(c7, "live_lane_timeframe", lambda: "1h")
    rows = _rows(100 - unread_rows, 6, tf="1h") + _rows(unread_rows, 0, tf="1h")
    assert bool(await c7.detect_mtf_health(await _db(rows), now=NOW)) is pages


def _bars_15m(dead: dict[int, int], pairs: int = 50):
    """The window as it looks at 15m: the 9 bars scored in the last 2h15m.

    `dead` maps a bar (1 = newest) to how many of its pairs had no read at all.
    """
    rows: list[tuple[str, datetime, dict | None]] = []
    for k in range(1, 10):
        ts = NOW - k * timedelta(minutes=15)
        rows += [("15m", ts, None)] * dead.get(k, 0)
        rows += [("15m", ts, ALL)] * (pairs - dead.get(k, 0))
    return rows


@pytest.mark.asyncio
async def test_one_dead_15m_bar_pages_at_once():
    """A wedge is caught on the first bar it empties, not the second."""
    found = await c7.detect_mtf_health(await _db(_bars_15m({1: 50})), now=NOW)
    assert [f.severity for f in found] == ["critical"]
    assert "alarm is at 95%" in found[0].summary


@pytest.mark.asyncio
async def test_the_worst_bar_seen_on_15m_does_not_page():
    """12-11 16:15Z, the worst bar in the 15m lane's first 25 hours: 6 pairs
    unread and 8 more timeframes missing, 86% of the bar. It cleared by the next
    bar, so over the window it is 98.4%, and a floor that paged on it would page
    on every such burst. (Prod had 51 pairs on that bar; 50 here.)"""
    rows = _bars_15m({1: 6})
    for i in range(3):  # SOL 3, CKB 2, ENA 3 -> 8 more missing
        rows[6 + i] = ("15m", NOW - timedelta(minutes=15),
                       {t: 0 for t in mtf.TIMEFRAMES[(3, 2, 3)[i]:]})
    db = await _db(rows)
    bars, coverage = await c7._coverage(db, NOW)
    assert (bars, round(coverage, 4)) == (450, 0.9837)
    assert await c7.detect_mtf_health(db, now=NOW) == []


@pytest.mark.asyncio
async def test_a_bar_with_no_votes_stored_counts_as_unread():
    rows = _rows(50, 6) + [("15m", NOW - timedelta(hours=1), None)] * 50
    found = await c7.detect_mtf_health(await _db(rows), now=NOW)
    assert "50%" in found[0].summary


@pytest.mark.asyncio
async def test_only_the_last_two_hours_count():
    """The bars are stamped with their OPEN, so the window reaches one bar further."""
    old = _rows(100, 0, age=timedelta(hours=2, minutes=16))
    assert await c7.detect_mtf_health(await _db(old + _rows(100, 6)), now=NOW) == []
    later = _rows(100, 0, age=timedelta(minutes=-1))
    assert await c7.detect_mtf_health(await _db(later + _rows(100, 6)), now=NOW) == []
    just_in = _rows(100, 0, age=timedelta(hours=2, minutes=14))
    assert await c7.detect_mtf_health(await _db(just_in + _rows(100, 6)), now=NOW)


@pytest.mark.asyncio
async def test_only_the_live_lane_counts():
    rows = _rows(100, 0, tf="1h") + _rows(100, 6)
    assert await c7.detect_mtf_health(await _db(rows), now=NOW) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("bars", "pages"), [(29, False), (30, True)])
async def test_too_few_bars_is_not_a_reading(bars: int, pages: bool):
    found = await c7.detect_mtf_health(await _db(_rows(bars, 0)), now=NOW)
    assert bool(found) is pages


@pytest.mark.asyncio
async def test_repeats_every_six_hours_while_it_lasts():
    db = await _db([
        ("15m", NOW + timedelta(hours=h) - timedelta(minutes=30), {})
        for h in range(8) for _ in range(40)
    ])
    paged = [h for h in range(8)
             if await c7.detect_mtf_health(db, now=NOW + timedelta(hours=h))]
    assert paged == [0, 6]


@pytest.mark.asyncio
async def test_speaks_up_again_at_once_when_it_gets_worse():
    """The disk watchdog's defect: an alarm that went quiet as things got worse."""
    minutes = timedelta(minutes=1)
    said = []
    for i, unread in enumerate((30, 40, 49, 50, 60, 70)):
        db = await _db(_rows(100 - unread, 6) + _rows(unread, 0))
        found = await c7.detect_mtf_health(db, now=NOW + i * minutes)
        said += [f.summary.split("read only ")[1][:3] for f in found]
    assert said == ["70%", "50%", "30%"]


@pytest.mark.asyncio
async def test_a_second_outage_is_not_mistaken_for_the_first():
    bad, good = await _db(_rows(100, 3)), await _db(_rows(100, 6))
    assert await c7.detect_mtf_health(bad, now=NOW)
    assert not await c7.detect_mtf_health(good, now=NOW + timedelta(minutes=5))
    assert await c7.detect_mtf_health(bad, now=NOW + timedelta(minutes=10))


@pytest.mark.asyncio
async def test_a_lane_that_stopped_writing_has_not_recovered():
    bad, silent = await _db(_rows(100, 3)), await _db([])
    assert await c7.detect_mtf_health(bad, now=NOW)
    assert not await c7.detect_mtf_health(silent, now=NOW + timedelta(minutes=5))
    assert not await c7.detect_mtf_health(bad, now=NOW + timedelta(minutes=10))


@pytest.mark.asyncio
async def test_says_cards_are_held_back_only_when_they_are(settings):
    held = await c7.detect_mtf_health(await _db(_rows(100, 3)), now=NOW)
    assert "held back" in held[0].summary
    c7.reset_for_tests()
    settings.MTF_UNREAD_BLOCKS = False
    sent = await c7.detect_mtf_health(await _db(_rows(100, 3)), now=NOW)
    assert "held back" not in sent[0].summary
    assert "without the full check" in sent[0].summary


# ---- client replacement --------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("times", "pages"), [(2, False), (3, True)])
async def test_pages_on_the_third_replacement(times: int, pages: bool):
    await asyncio.to_thread(_break_client, times)
    found = await c7.detect_mtf_health(await _db([]))
    assert bool(found) is pages
    if pages:
        assert found[0].severity == "critical"
        assert "3 times" in found[0].summary


@pytest.mark.asyncio
async def test_every_third_further_replacement_speaks_up_again():
    db, said = await _db([]), []
    for n in range(1, 10):
        await asyncio.to_thread(_break_client)
        if await c7.detect_mtf_health(db):
            said.append(n)
    assert said == [3, 6, 9]


@pytest.mark.asyncio
async def test_replacements_older_than_two_hours_do_not_count():
    await asyncio.to_thread(_break_client, 3)
    later = datetime.now(timezone.utc) + timedelta(hours=2, minutes=1)
    assert await c7.detect_mtf_health(await _db([]), now=later) == []


@pytest.mark.asyncio
async def test_a_second_run_of_replacements_is_not_mistaken_for_the_first():
    db, now = await _db([]), datetime.now(timezone.utc)
    await asyncio.to_thread(_break_client, 3)
    assert await c7.detect_mtf_health(db)
    later = now + timedelta(hours=2, minutes=30)
    assert not await c7.detect_mtf_health(db, now=later)
    mtf._pool_rebuilds.extend([later] * 3)
    assert await c7.detect_mtf_health(db, now=later + timedelta(minutes=5))


@pytest.mark.asyncio
async def test_one_wedge_failing_many_requests_is_one_replacement():
    client = mtf.get_rate_client()
    for _ in range(50):
        mtf._discard_rate_client(client)
    assert mtf.pool_rebuilds_since(NOW - timedelta(days=365)) == 1


@pytest.mark.asyncio
async def test_the_two_alarms_do_not_silence_each_other():
    await asyncio.to_thread(_break_client, 3)
    now = datetime.now(timezone.utc)
    quiet = await _db([])
    assert len(await c7.detect_mtf_health(quiet, now=now)) == 1
    dark = await _db([("15m", now - timedelta(hours=1), {})] * 100)
    found = await c7.detect_mtf_health(dark, now=now + timedelta(minutes=5))
    assert len(found) == 1 and "0%" in found[0].summary


# ---- the drill on the running backend ------------------------------------


@pytest.fixture
def drill_file(monkeypatch, tmp_path):
    f = tmp_path / "drill"
    monkeypatch.setattr(c7, "DRILL_FILE", f)
    return f


@pytest.mark.asyncio
async def test_a_drill_pages_once_with_the_real_reading(drill_file):
    db = await _db(_rows(100, 6))
    drill_file.touch()
    found = await c7.detect_mtf_health(db, now=NOW)
    assert [f.severity for f in found] == ["critical"]
    assert found[0].summary.startswith("DRILL")
    assert found[0].details == {"coverage": 1.0, "bars": 100}
    assert await c7.detect_mtf_health(db, now=NOW) == []


@pytest.mark.asyncio
async def test_a_drill_that_could_read_nothing_stays_quiet(drill_file):
    """Its message is the proof that the running alarm reads real data."""
    drill_file.touch()
    assert await c7.detect_mtf_health(await _db(_rows(29, 6)), now=NOW) == []


@pytest.mark.asyncio
async def test_a_drill_does_not_silence_a_real_outage(drill_file):
    drill_file.touch()
    assert await c7.detect_mtf_health(await _db(_rows(100, 0)), now=NOW)
    found = await c7.detect_mtf_health(await _db(_rows(100, 0)), now=NOW)
    assert len(found) == 1 and not found[0].summary.startswith("DRILL")


def test_the_probe_touches_the_file_the_alarm_looks_for():
    workflow = Path(__file__).parents[3] / ".github/workflows/ops-debug.yml"
    assert f"touch {c7.DRILL_FILE.as_posix()}" in workflow.read_text(encoding="utf-8")


# ---- wiring --------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_healer_sends_it_to_telegram(monkeypatch):
    sent: list[tuple[str, str]] = []

    async def fake_alert(message: str, *, level: str = "warning") -> bool:
        sent.append((level, message))
        return True

    async def fake_record(*a, **k) -> None: ...

    only = tuple(d for d in runner._DETECTORS if d[0].startswith("C7"))
    monkeypatch.setattr(runner, "_DETECTORS", only)
    monkeypatch.setattr(runner, "alert_admin", fake_alert)
    monkeypatch.setattr(runner, "record_finding", fake_record)
    await asyncio.to_thread(_break_client, 3)
    await runner.run_one_tick(await _db([]))
    assert [level for level, _ in sent] == ["critical"]
