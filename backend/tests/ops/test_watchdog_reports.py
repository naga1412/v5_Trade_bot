"""What the watchdog tells the operator about a worker it can restart.

Restarting a worker is an attempt. It used to be recorded as a recovery: the
alarm dropped to "warning", which nobody receives, so a nightly job that
failed was restarted every five minutes without anyone being told.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.ops import worker_supervisor, worker_watchdog

HOUR = 3600.0
DAY = 24 * HOUR


@pytest.fixture
def watchdog(monkeypatch):
    class Watchdog:
        telegram_up = True
        sent: list[tuple[str, str]] = []
        restarts: list[str] = []
        now = 0.0

        async def sees(self, **workers) -> None:
            """One tick. Each worker is given as its state, e.g. sync="stale"."""
            await worker_watchdog._alert_if_dead([
                {"name": n, "stateful": False, "staleness_seconds": 60,
                 "max_staleness_seconds": self.allowed, **(
                     s if isinstance(s, dict) else {"state": s})}
                for n, s in workers.items()
            ], now=self.now)

        allowed = 600

    w = Watchdog()
    w.sent, w.restarts = [], []

    async def alert(message: str, *, level: str = "warning") -> bool:
        if w.telegram_up:
            w.sent.append((level, message))
        return w.telegram_up

    async def restart(name: str) -> bool:
        w.restarts.append(name)
        return True

    monkeypatch.setattr(worker_watchdog, "alert_admin", alert)
    monkeypatch.setattr(worker_supervisor, "is_registered", lambda n: True)
    monkeypatch.setattr(worker_supervisor, "restart", restart)
    worker_watchdog._REPORTED_AT.clear()
    yield w
    worker_watchdog._REPORTED_AT.clear()


@pytest.mark.asyncio
async def test_a_restart_does_not_lower_the_alarm(watchdog):
    await watchdog.sees(sync="stale")
    assert watchdog.restarts == ["sync"]
    [(level, text)] = watchdog.sent
    assert level == "critical"
    assert "restarted, not yet known to have worked" in text


@pytest.mark.asyncio
async def test_still_broken_is_said_again_after_six_hours(watchdog):
    for watchdog.now in (0, 300, 6 * HOUR - 1):
        await watchdog.sees(sync="stale")
    assert len(watchdog.sent) == 1
    watchdog.now = 6 * HOUR
    await watchdog.sees(sync="stale")
    assert len(watchdog.sent) == 2


@pytest.mark.asyncio
async def test_a_nightly_job_is_said_again_the_next_night(watchdog):
    """It can't have changed sooner."""
    watchdog.allowed = 26 * HOUR
    for watchdog.now in (0, 6 * HOUR, DAY - 1):
        await watchdog.sees(sync="heartbeat_error")
    assert len(watchdog.sent) == 1
    watchdog.now = DAY
    await watchdog.sees(sync="heartbeat_error")
    assert len(watchdog.sent) == 2


@pytest.mark.asyncio
async def test_another_worker_failing_is_said_at_once(watchdog):
    await watchdog.sees(sync="stale", news="ok")
    watchdog.now = 300
    await watchdog.sees(sync="stale", news="stale")
    assert len(watchdog.sent) == 2
    assert "sync" in watchdog.sent[1][1] and "news" in watchdog.sent[1][1]


@pytest.mark.asyncio
async def test_a_worker_that_recovers_and_fails_again_is_said_again(watchdog):
    for state in ("stale", "ok", "stale"):
        await watchdog.sees(sync=state)
    assert len(watchdog.sent) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("not_recovered", [
    "no_signal",                           # its state could not be read
    {"state": "ok", "error_streak": 1},    # it reported again, with an error
])
async def test_only_a_worker_seen_working_counts_as_recovered(
    watchdog, not_recovered,
):
    for state in ("stale", not_recovered, "stale"):
        await watchdog.sees(sync=state)
    assert len(watchdog.sent) == 1


@pytest.mark.asyncio
async def test_a_report_telegram_refused_is_sent_on_the_next_tick(watchdog):
    watchdog.telegram_up = False
    await watchdog.sees(sync="stale")
    watchdog.telegram_up = True
    await watchdog.sees(sync="stale")
    assert len(watchdog.sent) == 1


@pytest.mark.asyncio
async def test_a_worker_reporting_errors_is_restarted_once_per_report(watchdog):
    """It's running, so restarting it every five minutes achieves nothing."""
    for watchdog.now in (0, 300, 600):
        await watchdog.sees(sync="heartbeat_error")
    assert watchdog.restarts == ["sync"]


@pytest.mark.asyncio
async def test_a_silent_worker_is_restarted_every_time(watchdog):
    for watchdog.now in (0, 300, 600):
        await watchdog.sees(sync="stale")
    assert watchdog.restarts == ["sync"] * 3


@pytest.mark.asyncio
async def test_a_worker_it_cannot_restart_is_still_said_every_time(watchdog):
    for watchdog.now in (0, 300):
        await watchdog.sees(live={"state": "stale", "stateful": True}, sync="stale")
    assert [level for level, _ in watchdog.sent] == ["critical", "critical"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streak, state", [(1, "ok"), (2, "heartbeat_error")])
async def test_starting_a_run_does_not_wipe_out_earlier_failures(
    monkeypatch, streak, state,
):
    """The fleet refresh reports at the start of a run that takes an hour. That
    report counted as a success, so it could fail every time unnoticed."""
    from app.ops.worker_registry import HEARTBEAT, WorkerSpec

    async def status(*_):
        return datetime.now(timezone.utc), "in_progress"

    async def age(*_):
        return 30.0

    async def details(*_):
        return None

    monkeypatch.setattr(worker_watchdog, "_fetch_heartbeat_status", status)
    monkeypatch.setattr(worker_watchdog, "_fetch_heartbeat_details", details)
    monkeypatch.setattr(worker_watchdog, "_staleness_seconds", age)
    monkeypatch.setattr(worker_watchdog, "_ERROR_STREAKS", {"fleet": streak})
    monkeypatch.setattr(worker_watchdog, "WORKER_REGISTRY", (WorkerSpec(
        name="fleet", description="", liveness_query=HEARTBEAT,
        max_staleness_seconds=6 * 3600, stateful=False,
    ),))
    [s] = await worker_watchdog.check_all_workers(None)
    assert (s["state"], s["error_streak"]) == (state, streak)
    assert worker_watchdog._ERROR_STREAKS == {"fleet": streak}
