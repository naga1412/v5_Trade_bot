"""Healer detector C9 -- has the nightly audit of the trade records finished?

A run that dies partway reports nothing, and nothing looks like no breaks. The
verifier writes a check_events row when it finishes, so the thing to look for
is that row not arriving.

The last page is read from healer_findings, not memory, so that a restart does
not repeat it. "Never recorded" pages too.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.healer.findings import HealerFinding
from app.ops.verifier_scheduler import RUN_CHECK_NAME

DETECTOR_NAME: str = "audit_overdue"

# A daily run plus two hours.
OVERDUE = timedelta(hours=26)
REPEAT_EVERY = timedelta(hours=24)


def _when(v: datetime | str | None) -> datetime | None:
    """SQLite gives timestamps back as text."""
    if isinstance(v, str):
        v = datetime.fromisoformat(v)
    if v is not None and v.tzinfo is None:
        v = v.replace(tzinfo=timezone.utc)
    return v


async def detect_audit_overdue(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
) -> list[HealerFinding]:
    now = now or datetime.now(timezone.utc)
    async with session_factory() as session:
        finished = _when((await session.execute(
            sa.text(
                "SELECT max(last_seen_at) FROM check_events "
                "WHERE check_name = :n AND status <> 'error'"
            ),
            {"n": RUN_CHECK_NAME},
        )).scalar())
        paged = _when((await session.execute(
            sa.text(
                "SELECT max(detected_at) FROM healer_findings WHERE detector_name = :n"
            ),
            {"n": DETECTOR_NAME},
        )).scalar())

    if finished is not None and now - finished <= OVERDUE:
        return []
    # A run since the last page means this is a new problem.
    if paged is not None and now - paged < REPEAT_EVERY and (
        finished is None or finished < paged
    ):
        return []
    last = "none is on record" if finished is None else (
        f"the last one finished at {finished:%d %b %H:%M} UTC"
    )
    return [HealerFinding(
        DETECTOR_NAME, "critical",
        f"The nightly check that the trade records are unaltered has not "
        f"finished in the last 26 hours; {last}. Until one does, nothing is "
        f"checking them.",
        {"last_finished": finished.isoformat() if finished else None},
    )]


__all__ = ["OVERDUE", "detect_audit_overdue"]
