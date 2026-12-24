"""Prove that the alarms which used to reach nobody now reach the phone.

Each one is made to happen for real, the drill checks that it did, and only
then is the message looked for, with Telegram's receipt:

1. a worker stops reporting: one message, none while it stays stopped, and
   another when a second worker stops;
2. every live pair goes stale (healer C3): a warning, then a critical one;
3. a row of live_trades is altered, in this process's memory only: a break no
   night has recorded is a message at once, one already recorded is silent on
   an ordinary night and a message on a Monday.

It runs in its own process and changes nothing in the database. The workers it
stops and restarts are its own.

    docker compose exec -T backend python scripts/alerts_drill.py
"""
from __future__ import annotations

import asyncio
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import audit_verify  # noqa: E402
from app.healer import detectors, runner  # noqa: E402
from app.ops import verifier_scheduler, worker_supervisor, worker_watchdog  # noqa: E402
from app.ops.worker_registry import WorkerSpec  # noqa: E402
from scripts.healer_c7_selftest import Phone  # noqa: E402

MONDAY, TUESDAY = datetime(2026, 12, 14, tzinfo=UTC), datetime(2026, 12, 15, tzinfo=UTC)


def stopped(name: str) -> WorkerSpec:
    """A worker whose last sign of life, read from the real database, was an hour ago."""
    worker_supervisor.register(name, lambda: asyncio.create_task(asyncio.sleep(600)))
    return WorkerSpec(
        name=name, description="drill", stateful=False, max_staleness_seconds=60,
        liveness_query="SELECT now() - interval '1 hour'",
    )


async def main() -> int:
    from app.db.session import get_session_factory

    logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs the bot token
    sessions = get_session_factory()
    phone, wrong = Phone(), []

    def check(why: str, good: bool, got: object = "") -> None:
        print(f"{'PASS' if good else 'FAIL'}  {why}" + (f": {got}" if not good else ""), flush=True)
        if not good:
            wrong.append(why)

    async def alert(message: str, *, level: str = "warning") -> bool:
        return await phone.alert(f"DRILL, nothing is wrong. {message}", level=level)

    async def nothing(*a: Any, **k: Any) -> None: ...

    async def expect(why: str, step: Any, *words: str) -> None:
        before = len(phone.sent)
        await step
        new = phone.sent[before:]
        good = not new if not words else (
            len(new) == 1 and new[0][1] is not None
            and all(w in new[0][0] for w in words)
        )
        check(why, good, new)

    worker_watchdog.alert_admin = alert  # type: ignore[assignment]
    runner.alert_admin = alert  # type: ignore[assignment]
    verifier_scheduler.alert_admin = alert  # type: ignore[assignment]
    runner.record_finding = nothing  # type: ignore[assignment]
    verifier_scheduler._record_violation = nothing  # type: ignore[assignment]
    verifier_scheduler._record_run = nothing  # type: ignore[assignment]
    runner._DETECTORS = ((
        "C3", detectors.detect_per_symbol_prediction_freshness,
    ),)
    detectors._container_uptime_seconds = lambda: 1e6  # type: ignore[assignment]
    verifier_scheduler._tables_to_verify = lambda: ("live_trades",)  # type: ignore[assignment]

    await phone.alert(
        "DRILL starting: the next 6 messages test alarms that used to reach "
        "nobody. Nothing is wrong with the bot.", level="critical",
    )

    print("1. a worker stops")
    watched: list[WorkerSpec] = []
    worker_watchdog.WORKER_REGISTRY = watched  # type: ignore[assignment]

    async def watchdog_tick() -> None:
        statuses = await worker_watchdog.check_all_workers(sessions)
        check("  (the watchdog sees it stopped)",
              [s["state"] for s in statuses] == ["stale"] * len(watched), statuses)
        await worker_watchdog._alert_if_dead(statuses)

    watched.append(stopped("drill_one"))
    first = worker_supervisor.get_task("drill_one")
    await expect("said once", watchdog_tick(), "drill_one", "not yet known to have worked")
    check("  (it was really restarted)", worker_supervisor.get_task("drill_one") is not first)
    await expect("not repeated", watchdog_tick())
    watched.append(stopped("drill_two"))
    await expect("said at once when another stops", watchdog_tick(), "drill_one", "drill_two")

    print("2. every live pair goes stale")
    await expect("quiet while they are not", runner.run_one_tick(sessions))
    detectors._c3_stale_after_seconds = lambda _tf: 0  # type: ignore[assignment]
    await expect("a warning", runner.run_one_tick(sessions), "universe stall observed")
    view = detectors.c3_running_view()
    check("  (every pair was stale)", bool(view.get("expected")) and view["stale"] == view["expected"], view)
    await expect("then critical", runner.run_one_tick(sessions), "UNIVERSE STALL")

    print("3. a broken audit chain")
    async with sessions() as s:
        chain = await verifier_scheduler.verify_chain(s, "live_trades")
    check("  (it is intact)", chain.ok and chain.last_id > 1, chain)
    real, altered = audit_verify.expected_hash, chain.last_id

    def expected_hash(table: str, row: dict[str, Any], **k: Any) -> str:
        if row["id"] == altered:
            row = {**row, "symbol": "ALTERED"}
        return real(table, row, **k)

    audit_verify.expected_hash = expected_hash
    night = verifier_scheduler._check_all_chains
    await expect("a new break is said at once", night(sessions, now=TUESDAY),
                 f"live_trades from row {altered}")
    altered = 1  # recorded every night until 24 December
    await expect("a known one is silent on an ordinary night", night(sessions, now=TUESDAY))
    await expect("said on a Monday", night(sessions, now=MONDAY), "live_trades from row 1")

    await phone.alert(
        "DRILL over: you should have had 6 messages since the one that said "
        "it was starting.", level="critical",
    )
    lost = [m for m, receipt in phone.sent if receipt is None]
    print(f"{len(phone.sent) - len(lost)} of {len(phone.sent)} messages have a "
          f"Telegram receipt; {len(wrong)} checks failed")
    return 1 if wrong or lost else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
