"""Check a hash-chained table: every row, in id order, a batch at a time.

The whole table used to be read into memory at once. By 18 December 2026 that
was enough to run the host out of memory, and the kernel killed the backend on
six nights.
"""
import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.audit import GENESIS_HASH, _assert_table_registered
from app.db.audit_rederive import EARLIER, JSON_COLUMNS, ONCE_HASHED, expected_hash

BATCH_ROWS: int = 500
KEEP_VIOLATIONS: int = 5
# A changed row has every form tried on it, which is slow. Past this many the
# table is broken wholesale and only the likeliest forms are tried.
_TRY_ALL_UNTIL: int = 100
_LIKELY_FORMS: int = 4


@dataclass
class Violation:
    row_id: int
    expected: str
    actual: str


@dataclass
class VerifyResult:
    ok: bool = True
    rows_checked: int = 0
    last_id: int = 0
    # How many rows are broken, and the first few of them.
    broken: int = 0
    violations: list[Violation] = field(default_factory=list)


class _Walk:
    """The chain's state between batches."""

    def __init__(self, table: str) -> None:
        self.table = table
        self.result = VerifyResult()
        self.prev = GENESIS_HASH
        self.earlier: deque[str] = deque([GENESIS_HASH], maxlen=EARLIER)

    def check(self, rows: list[dict[str, Any]]) -> None:
        r = self.result
        for row in rows:
            expected = expected_hash(
                self.table, row, earlier=self.earlier,
                forms=None if r.broken < _TRY_ALL_UNTIL else _LIKELY_FORMS,
            )
            if row["prev_hash"] != self.prev or row["row_hash"] != expected:
                r.ok = False
                r.broken += 1
                if len(r.violations) < KEEP_VIOLATIONS:
                    r.violations.append(Violation(
                        row_id=row["id"], expected=expected, actual=row["row_hash"],
                    ))
            r.rows_checked += 1
            r.last_id = row["id"]
            self.prev = row["row_hash"]
            self.earlier.append(row["row_hash"])


async def verify_chain(
    session: AsyncSession, table: str, *, columns: list[str] | None = None,
    batch_rows: int = BATCH_ROWS,
) -> VerifyResult:
    """Check every row up to the highest id at the start.

    A row is broken if its prev_hash is not the row_hash of the row before it,
    or its content does not reproduce its row_hash. Columns outside
    ``HASH_PAYLOAD_COLUMNS`` are not part of the chain and are not read.
    ``columns`` narrows it further.

    The hashing runs in a thread, so the event loop is free throughout.

    Fail-secure: raises ValueError if ``table`` is not registered in
    HASH_PAYLOAD_COLUMNS.
    """
    hashed = _assert_table_registered(table)
    present = (await session.execute(
        sa.text(f"SELECT * FROM {table} WHERE 1 = 0")
    )).keys()
    wanted = hashed | set(ONCE_HASHED.get(table, ()))
    if columns is not None:
        wanted &= set(columns)
    as_text = JSON_COLUMNS.get(table, ())
    select = ", ".join(["id", "prev_hash", "row_hash"] + [
        f"CAST({c} AS TEXT) AS {c}" if c in as_text else c
        for c in present if c in wanted
    ])
    top = (await session.execute(sa.text(f"SELECT max(id) FROM {table}"))).scalar()

    walk = _Walk(table)
    while top is not None and walk.result.last_id < top:
        rows = [dict(r._mapping) for r in (await session.execute(
            sa.text(
                f"SELECT {select} FROM {table} "
                "WHERE id > :after AND id <= :top ORDER BY id LIMIT :n"
            ),
            {"after": walk.result.last_id, "top": top, "n": batch_rows},
        )).all()]
        if not rows:
            break
        await asyncio.to_thread(walk.check, rows)
    return walk.result
