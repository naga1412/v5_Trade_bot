"""Run the nightly audit's own check over every table, and measure it.

READ-ONLY: the session refuses writes, and nothing is recorded or sent.

    python scripts/verify_audit_replay.py

Exits 1 if a row is broken or a table can't be read, 2 if memory grew by more
than GROWTH_LIMIT_MB.
"""
from __future__ import annotations

import asyncio
import os
import resource
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sqlalchemy as sa  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402

from app.db.audit import HASH_PAYLOAD_COLUMNS  # noqa: E402
from app.db.audit_verify import verify_chain  # noqa: E402

GROWTH_LIMIT_MB: int = 200


def peak_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


async def longest_stall(stop: asyncio.Event) -> float:
    """The longest the event loop went without running this, in seconds."""
    worst, last = 0.0, time.monotonic()
    while not stop.is_set():
        await asyncio.sleep(0.01)
        now = time.monotonic()
        worst, last = max(worst, now - last), now
    return worst


async def main() -> int:
    engine = create_async_engine(
        os.environ["DATABASE_URL"],
        connect_args={"server_settings": {"default_transaction_read_only": "on"}},
    )
    async with AsyncSession(engine) as session:
        await session.execute(sa.text("SELECT 1"))
    before, began, good = peak_mb(), time.monotonic(), True
    stop = asyncio.Event()
    stall = asyncio.create_task(longest_stall(stop))
    for table in HASH_PAYLOAD_COLUMNS:
        t0 = time.monotonic()
        try:
            async with AsyncSession(engine) as session:
                r = await verify_chain(session, table)
        except Exception as e:  # noqa: BLE001
            print(f"{table}: NOT CHECKED, {type(e).__name__}: {str(e)[:300]}")
            good = False
            continue
        good &= r.ok
        print(
            f"{table}: rows={r.rows_checked} last_id={r.last_id} broken={r.broken} "
            f"in {time.monotonic() - t0:.1f}s, peak {peak_mb():.0f} MB",
            flush=True,
        )
        for v in r.violations:
            print(f"  BROKEN at row {v.row_id}")
    stop.set()
    grew = peak_mb() - before
    print(
        f"\nTOTAL {time.monotonic() - began:.1f}s, memory {before:.0f} -> "
        f"{peak_mb():.0f} MB (+{grew:.0f}), longest event-loop stall "
        f"{await stall:.2f}s"
    )
    await engine.dispose()
    if not good:
        print("NOT INTACT")
        return 1
    if grew > GROWTH_LIMIT_MB:
        print(f"INTACT, but memory grew by more than {GROWTH_LIMIT_MB} MB")
        return 2
    print("INTACT: every row links and reproduces its hash")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
