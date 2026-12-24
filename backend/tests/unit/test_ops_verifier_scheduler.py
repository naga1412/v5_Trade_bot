"""Unit tests for the audit verifier scheduler — Phase D2.

Validates:
    1. seconds_until_next_utc_hour math (now → next 03:00 UTC)
    2. Loop calls verify_chain for every chained table once per iteration,
       cancellation propagates cleanly
    3. On verify_chain.ok=False the loop calls alert_admin AND writes an
       audit_violations row (via _record_violation)
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

import app.ops.verifier_scheduler as vs
from app.db.audit import HASH_PAYLOAD_COLUMNS
from app.db.audit_verify import VerifyResult, Violation
from app.ops.verifier_scheduler import (
    _tables_to_verify,
    run_audit_verifier_loop,
    seconds_until_next_utc_hour,
)


def test_seconds_until_next_utc_hour_basic() -> None:
    now = datetime(2025, 1, 1, 1, 30, tzinfo=timezone.utc)
    assert seconds_until_next_utc_hour(3, now) == 90 * 60  # 1.5h

    # Exactly at the target hour → wraps to next day (never zero, never busy-loops)
    now2 = datetime(2025, 1, 1, 3, 0, 0, tzinfo=timezone.utc)
    assert seconds_until_next_utc_hour(3, now2) == 24 * 3600

    # Naive datetime is interpreted as UTC.
    now3 = datetime(2025, 1, 1, 1, 30)
    assert seconds_until_next_utc_hour(3, now3) == 90 * 60


def test_the_run_starts_five_minutes_after_the_bar_close() -> None:
    at = vs.seconds_until_next_utc_hour
    assert at(3, datetime(2025, 1, 1, 3, 0, tzinfo=timezone.utc), 5) == 300
    assert at(3, datetime(2025, 1, 1, 3, 5, tzinfo=timezone.utc), 5) == 24 * 3600
    assert vs.VERIFIER_MINUTE % 15 == 5


async def _factory_with_violations_table() -> async_sessionmaker[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(sa.text(
            "CREATE TABLE auth_violations ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "attempted_email TEXT NOT NULL, "
            "attempted_at TEXT NOT NULL DEFAULT (datetime('now')), "
            "reason TEXT NOT NULL, "
            "jwt_sub TEXT, request_path TEXT)"
        ))
        await conn.execute(sa.text(
            "CREATE TABLE check_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, check_name TEXT, "
            "check_kind TEXT, status TEXT, granularity TEXT, bucket_date TEXT, "
            "subject TEXT, observed_count INTEGER, detail TEXT, "
            "first_seen_at TEXT, last_seen_at TEXT)"
        ))
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest.mark.asyncio
async def test_verifier_loop_calls_verify_chain_for_each_chained_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loop runs one iteration then exits via injected _sleep that raises."""
    sleep_calls: list[float] = []
    verify_calls: list[str] = []

    async def _sleep(s: float) -> None:
        sleep_calls.append(s)
        if len(sleep_calls) >= 2:  # exit after the 1st verify round
            raise asyncio.CancelledError()

    async def _fake_verify(
        session: AsyncSession, table: str,
    ) -> VerifyResult:
        verify_calls.append(table)
        return VerifyResult(ok=True, rows_checked=10)

    monkeypatch.setattr(
        "app.ops.verifier_scheduler.verify_chain", _fake_verify,
    )

    factory = await _factory_with_violations_table()

    with pytest.raises(asyncio.CancelledError):
        await run_audit_verifier_loop(
            factory,
            _sleep=_sleep,
            _now=lambda: datetime(2025, 1, 1, 2, 0, tzinfo=timezone.utc),
        )

    assert set(verify_calls) == set(HASH_PAYLOAD_COLUMNS.keys())


TUESDAY = datetime(2025, 1, 7, 3, 0, tzinfo=timezone.utc)
MONDAY = datetime(2025, 1, 6, 3, 0, tzinfo=timezone.utc)


@pytest.fixture
async def nightly(monkeypatch: pytest.MonkeyPatch):
    """The nightly check, with the broken tables and Telegram's answer scripted."""

    class Nightly:
        broken: dict[str, int] = {}    # table -> first broken row
        unreadable: set[str] = set()
        telegram_up = True
        sent: list[tuple[str, str]] = []

        async def runs(self, day: datetime = TUESDAY) -> None:
            await vs._check_all_chains(factory, now=day)

        async def run_records(self) -> list[tuple[str, dict[str, Any]]]:
            async with factory() as s:
                return [(r.status, json.loads(r.detail)) for r in (await s.execute(
                    sa.text("SELECT status, detail FROM check_events ORDER BY id")
                )).all()]

        async def lose_the_record_table(self) -> None:
            async with factory() as s:
                await s.execute(sa.text("DROP TABLE check_events"))
                await s.commit()

        async def recorded(self) -> list[str]:
            async with factory() as s:
                return [r.reason for r in (await s.execute(
                    sa.text("SELECT reason FROM auth_violations ORDER BY id")
                )).all()]

    n, factory = Nightly(), await _factory_with_violations_table()
    n.broken, n.unreadable, n.sent = {}, set(), []

    async def verify(_session: AsyncSession, table: str) -> VerifyResult:
        if table in n.unreadable:
            raise RuntimeError("cannot read it")
        row = n.broken.get(table)
        if row is None:
            return VerifyResult(ok=True, rows_checked=5)
        return VerifyResult(ok=False, rows_checked=5, violations=[
            Violation(row_id=row, expected="abc", actual="xyz"),
        ])

    async def alert(msg: str, *, level: str = "warning") -> bool:
        if n.telegram_up:
            n.sent.append((level, msg))
        return n.telegram_up

    monkeypatch.setattr(vs, "verify_chain", verify)
    monkeypatch.setattr(vs, "alert_admin", alert)
    return n


@pytest.mark.asyncio
async def test_broken_chains_are_one_page_and_a_record_each(nightly) -> None:
    nightly.broken = {"predictions": 1, "live_trades": 42}
    await nightly.runs()
    [(level, text)] = nightly.sent
    assert level == "critical"
    assert "predictions from row 1" in text and "live_trades from row 42" in text
    assert await nightly.recorded() == [
        "audit_chain_broken:predictions:1", "audit_chain_broken:live_trades:42",
    ]


@pytest.mark.asyncio
async def test_unbroken_chains_are_silent(nightly) -> None:
    await nightly.runs(MONDAY)
    assert nightly.sent == []


@pytest.mark.asyncio
async def test_a_known_break_is_silent_until_monday(nightly) -> None:
    """Four have been found every night for months."""
    nightly.broken = {"predictions": 1}
    await nightly.runs()
    await nightly.runs()
    assert len(nightly.sent) == 1
    await nightly.runs(MONDAY)
    assert len(nightly.sent) == 2
    assert len(await nightly.recorded()) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("now_broken", [
    {"live_trades": 1, "predictions": 1},  # another table, checked first
    {"live_trades": 7},
])
async def test_a_new_break_is_said_the_same_night(nightly, now_broken) -> None:
    nightly.broken = {"live_trades": 1}
    await nightly.runs()
    nightly.broken = now_broken
    await nightly.runs()
    assert len(nightly.sent) == 2


@pytest.mark.asyncio
async def test_a_page_that_was_refused_fails_the_run(nightly) -> None:
    """The watchdog pages on a failed run, so the break isn't lost."""
    nightly.broken, nightly.telegram_up = {"predictions": 1}, False
    with pytest.raises(RuntimeError, match="predictions from row 1"):
        await nightly.runs()


@pytest.mark.asyncio
async def test_a_table_that_cannot_be_checked_fails_the_run(nightly) -> None:
    """It used to end in a heartbeat saying the night went well."""
    nightly.broken, nightly.unreadable = {"live_trades": 1}, {"predictions"}
    with pytest.raises(RuntimeError, match="predictions"):
        await nightly.runs()
    assert len(nightly.sent) == 1  # the others were still checked


@pytest.mark.asyncio
async def test_each_run_is_recorded(nightly) -> None:
    await nightly.runs()
    nightly.broken = {"live_trades": 9}
    await nightly.runs()
    nightly.unreadable = {"predictions"}
    with pytest.raises(RuntimeError):
        await nightly.runs()
    (s1, d1), (s2, _), (s3, d3) = await nightly.run_records()
    assert (s1, s2, s3) == ("ok", "violation", "error")
    assert set(d1["tables"]) == set(HASH_PAYLOAD_COLUMNS)
    assert d1["tables"]["predictions"]["rows"] == 5 and d1["finished_at"]
    assert d3["not_checked"] == ["predictions"]


@pytest.mark.asyncio
async def test_a_break_is_paged_even_if_the_run_cannot_be_recorded(nightly) -> None:
    nightly.broken = {"live_trades": 9}
    await nightly.lose_the_record_table()
    with pytest.raises(RuntimeError, match="record of this run"):
        await nightly.runs()
    assert len(nightly.sent) == 1


@pytest.mark.asyncio
async def test_verifier_loop_per_table_exception_does_not_abort_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A verify_chain crash for one table is logged; the loop continues."""
    seen: list[str] = []

    async def _fake_verify(
        session: AsyncSession, table: str,
    ) -> VerifyResult:
        seen.append(table)
        if table == next(iter(HASH_PAYLOAD_COLUMNS)):
            raise RuntimeError("boom")
        return VerifyResult(ok=True, rows_checked=3)

    monkeypatch.setattr("app.ops.verifier_scheduler.verify_chain", _fake_verify)

    sleep_count = [0]

    async def _sleep(s: float) -> None:
        sleep_count[0] += 1
        if sleep_count[0] >= 2:
            raise asyncio.CancelledError()

    factory = await _factory_with_violations_table()

    with pytest.raises(asyncio.CancelledError):
        await run_audit_verifier_loop(
            factory,
            _sleep=_sleep,
            _now=lambda: datetime(2025, 1, 1, 2, 0, tzinfo=timezone.utc),
        )

    # Every chained table was attempted, even after the first one raised.
    assert set(seen) == set(HASH_PAYLOAD_COLUMNS.keys())


# ---------------------------------------------------------------------------
# PR-FU24-VERIFIER-COLUMN-DRIFT — Component A regression tests
# ---------------------------------------------------------------------------


def test_chained_tables_dict_removed() -> None:
    """Regression: the legacy `CHAINED_TABLES` dict must not come back.

    PR-FU24-VERIFIER-COLUMN-DRIFT replaced the hand-maintained per-table
    column lists with iteration over HASH_PAYLOAD_COLUMNS so writer and
    verifier stay in lockstep. A re-introduction would re-open the same
    column-drift class of bug that produced false `audit_chain_broken`
    alarms on row_id=1 every night.
    """
    import app.ops.verifier_scheduler as vs
    assert not hasattr(vs, "CHAINED_TABLES")


def test_verifier_covers_all_chained_tables() -> None:
    """Verifier iterates every table registered in HASH_PAYLOAD_COLUMNS.

    Pre-fix: 3 of 8 tables walked (predictions, paper_trades, shadow_trades).
    Post-fix: all 8 tables walked. If HASH_PAYLOAD_COLUMNS gains a new
    table later, the verifier picks it up automatically — no second
    edit point required.
    """
    tables = set(_tables_to_verify())
    assert tables == set(HASH_PAYLOAD_COLUMNS.keys())
    assert len(tables) >= 8


def test_verifier_ignores_dispatch_decisions() -> None:
    """Item 3 (2026-08-14): dispatch_decisions is telemetry, not a
    financial ledger -- deliberately never registered in
    HASH_PAYLOAD_COLUMNS or NON_HASHED_ALLOW_LIST. Since the verifier
    only walks HASH_PAYLOAD_COLUMNS.keys(), it's structurally invisible
    to the nightly audit-chain verifier without needing any guard code."""
    assert "dispatch_decisions" not in set(_tables_to_verify())
    assert "dispatch_decisions" not in HASH_PAYLOAD_COLUMNS


@pytest.mark.asyncio
async def test_verifier_calls_verify_chain_without_columns_kwarg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The verifier must use the whitelist-native verify_chain path.

    PR-FU24-VERIFIER-COLUMN-DRIFT: passing `columns=[...]` selects the
    legacy path in verify_chain that hashes only those columns —
    guaranteed mismatch when the local list drifts from HASH_PAYLOAD_COLUMNS.
    The fix is to call verify_chain(session, table) (no `columns=`) so
    verify_chain itself derives the column set from HASH_PAYLOAD_COLUMNS.
    """
    seen_kwargs: list[dict[str, object]] = []

    async def _fake_verify(
        session: AsyncSession, table: str, **kwargs: object,
    ) -> VerifyResult:
        seen_kwargs.append(kwargs)
        return VerifyResult(ok=True, rows_checked=0)

    monkeypatch.setattr(
        "app.ops.verifier_scheduler.verify_chain", _fake_verify,
    )

    sleep_calls: list[float] = []

    async def _sleep(s: float) -> None:
        sleep_calls.append(s)
        if len(sleep_calls) >= 2:
            raise asyncio.CancelledError()

    factory = await _factory_with_violations_table()

    with pytest.raises(asyncio.CancelledError):
        await run_audit_verifier_loop(
            factory,
            _sleep=_sleep,
            _now=lambda: datetime(2025, 1, 1, 2, 0, tzinfo=timezone.utc),
        )

    assert seen_kwargs, "verify_chain was never called"
    for kw in seen_kwargs:
        assert "columns" not in kw, (
            f"verify_chain called with `columns=` (legacy path); "
            f"kwargs were {kw}"
        )


@pytest.mark.asyncio
async def test_verifier_reports_no_break_when_chain_actually_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Happy path: ok=True for every table → no alert, no auth_violations row.

    Distinct from the existing detect-break test: this one asserts the
    NEGATIVE — that a fully-intact chain does NOT trigger any alarm.
    """
    alerts: list[tuple[str, str]] = []

    async def _fake_alert(msg: str, *, severity: str = "warning") -> bool:
        alerts.append((msg, severity))
        return True

    async def _fake_verify(
        session: AsyncSession, table: str,
    ) -> VerifyResult:
        return VerifyResult(ok=True, rows_checked=5)

    monkeypatch.setattr("app.ops.verifier_scheduler.verify_chain", _fake_verify)
    monkeypatch.setattr("app.ops.verifier_scheduler.alert_admin", _fake_alert)

    sleep_calls: list[float] = []

    async def _sleep(s: float) -> None:
        sleep_calls.append(s)
        if len(sleep_calls) >= 2:
            raise asyncio.CancelledError()

    factory = await _factory_with_violations_table()

    with pytest.raises(asyncio.CancelledError):
        await run_audit_verifier_loop(
            factory,
            _sleep=_sleep,
            _now=lambda: datetime(2025, 1, 1, 2, 0, tzinfo=timezone.utc),
        )

    assert alerts == []


@pytest.mark.asyncio
async def test_a_run_says_it_has_started_before_it_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale verifier is restarted by the watchdog every five minutes, and a
    restart cancels a run. The beat at the start stops it being stale."""
    order: list[str] = []

    async def beat(_f: Any, _name: str, *, status: str = "ok", **_k: Any) -> None:
        order.append(status)

    async def check(_f: Any) -> None:
        order.append("checked")

    async def awake() -> bool:
        return False

    async def sleep(_s: float) -> None:
        if order:
            raise asyncio.CancelledError

    monkeypatch.setattr(vs, "record_heartbeat", beat)
    monkeypatch.setattr(vs, "_check_all_chains", check)
    monkeypatch.setattr("app.ops.pause_state.is_paused", awake)
    with pytest.raises(asyncio.CancelledError):
        await run_audit_verifier_loop(None, _sleep=sleep)  # type: ignore[arg-type]
    assert order == ["in_progress", "checked", "ok"]
