"""C9 pages when no nightly audit has finished in 26 hours."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.healer import runner
from app.healer.audit_run_detector import DETECTOR_NAME, detect_audit_overdue

NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as c:
        await c.execute(sa.text(
            "CREATE TABLE check_events (check_name TEXT, status TEXT, last_seen_at TEXT)"))
        await c.execute(sa.text(
            "CREATE TABLE healer_findings (detector_name TEXT, detected_at TEXT)"))
    yield async_sessionmaker(engine)
    await engine.dispose()


async def ran(db, hours_ago: float, status: str = "ok", name: str = "audit_chain_run") -> None:
    async with db() as s:
        await s.execute(sa.text("INSERT INTO check_events VALUES (:n, :s, :t)"), {
            "n": name, "s": status, "t": (NOW - timedelta(hours=hours_ago)).isoformat()})
        await s.commit()


async def paged(db, hours_ago: float) -> None:
    async with db() as s:
        await s.execute(sa.text("INSERT INTO healer_findings VALUES (:n, :t)"), {
            "n": DETECTOR_NAME, "t": (NOW - timedelta(hours=hours_ago)).isoformat()})
        await s.commit()


async def pages(db) -> int:
    found = await detect_audit_overdue(db, now=NOW)
    assert all(f.severity == "critical" for f in found)
    return len(found)


@pytest.mark.parametrize(("hours", "n"), [(1, 0), (26, 0), (26.1, 1), (120, 1)])
async def test_it_pages_after_26_hours(db, hours: float, n: int) -> None:
    await ran(db, hours)
    assert await pages(db) == n


async def test_never_recorded_pages(db) -> None:
    assert await pages(db) == 1


async def test_a_run_that_found_a_break_did_finish(db) -> None:
    await ran(db, 1, "violation")
    assert await pages(db) == 0


async def test_a_run_that_missed_a_table_did_not_finish(db) -> None:
    await ran(db, 30)
    await ran(db, 1, "error")
    assert await pages(db) == 1


async def test_another_checks_row_does_not_count(db) -> None:
    await ran(db, 1, name="mtf_kline_fetch_failed")
    assert await pages(db) == 1


async def test_it_repeats_daily_and_survives_a_restart(db) -> None:
    await ran(db, 60)
    await paged(db, 23)
    assert await pages(db) == 0


async def test_it_says_so_again_after_a_day(db) -> None:
    await ran(db, 60)
    await paged(db, 24)
    assert await pages(db) == 1


async def test_a_run_since_the_last_page_makes_it_a_new_problem(db) -> None:
    await paged(db, 23)
    await ran(db, 26.5)
    assert await pages(db) == 0  # that run came before the page
    await ran(db, 26.2)
    assert await pages(db) == 0


def test_the_running_healer_has_it() -> None:
    assert ("C9_audit_overdue", detect_audit_overdue) in runner._DETECTORS
