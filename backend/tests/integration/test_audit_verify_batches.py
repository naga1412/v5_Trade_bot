"""The nightly audit reads in batches. A break must be found wherever it falls."""
from __future__ import annotations

import json
import threading
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db import audit_verify
from app.db.audit import insert_with_chain
from app.db.audit_verify import KEEP_VIOLATIONS, verify_chain

BATCH = 5
ROWS = 12  # batches of ids 1-5, 6-10, 11-12

# As the live lane writes it, in the order it writes it.
SCORES: dict[str, Any] = {
    "1": {"direction": "SHORT", "strength": 0.5, "confidence": 0.6, "notes": "x"},
    "2": None, "10": None,
    "traps_fired": [{
        "trap_id": "price_extreme", "severity": "soft", "side": "both",
        "reason": "r", "evidence": {"zeta": 1.5, "a": 2},
    }],
    "static_score": -0.02, "brain_adjust": 1.0, "trap_factor": 1.0,
    "news_multiplier": 1.0, "direction_penalty": 1.0, "final": -0.02,
    "tier": "NO_SIGNAL",
    "features": {"ls_account_ratio": None, "taker_buy_sell_ratio": 1e16,
                 "oi_4h_delta": None, "oi_24h_delta": 0.1},
}


def as_jsonb(v: Any) -> Any:
    """What Postgres makes of it: keys by length then name, no -0.0, no 1e+16."""
    if isinstance(v, dict):
        return {k: as_jsonb(v[k]) for k in sorted(v, key=lambda k: (len(k), k))}
    if isinstance(v, list):
        return [as_jsonb(x) for x in v]
    if isinstance(v, float) and v.is_integer() and (v == 0 or abs(v) >= 1e16):
        return int(v)
    return v


@pytest.fixture
async def chain():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(sa.text(
            "CREATE TABLE predictions (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "symbol TEXT, layer_scores TEXT, p_win REAL, "
            "prev_hash TEXT NOT NULL, row_hash TEXT NOT NULL)"
        ))
    async with AsyncSession(engine) as s:
        for i in range(1, ROWS + 1):
            await insert_with_chain(s, "predictions", {
                "symbol": f"S{i}", "layer_scores": json.dumps(SCORES), "p_win": 0.5,
            })
        await s.execute(
            sa.text("UPDATE predictions SET layer_scores = :v"),
            {"v": json.dumps(as_jsonb(SCORES))},
        )
        await s.commit()
        yield s
    await engine.dispose()


async def broken_rows(s: AsyncSession) -> list[int]:
    r = await verify_chain(s, "predictions", batch_rows=BATCH)
    assert r.ok is (r.broken == 0) and r.broken == len(r.violations)
    return [v.row_id for v in r.violations]


async def test_an_intact_table_passes_with_its_json_reordered(chain) -> None:
    r = await verify_chain(chain, "predictions", batch_rows=BATCH)
    assert (r.ok, r.rows_checked, r.last_id, r.violations) == (True, ROWS, ROWS, [])


@pytest.mark.parametrize("scores", [
    {**SCORES, "static_score": -0.0, "traps_fired": []},
    {k: v for k, v in SCORES.items() if k != "features"},
    {"2": {"direction": "NEUTRAL", "strength": -0.0, "confidence": 0.4, "notes": ""}},
])
async def test_other_forms_the_writers_have_used(chain, scores: dict[str, Any]) -> None:
    await insert_with_chain(chain, "predictions", {
        "symbol": "S", "layer_scores": json.dumps(scores)})
    await chain.execute(
        sa.text(f"UPDATE predictions SET layer_scores = :v WHERE id = {ROWS + 1}"),
        {"v": json.dumps(as_jsonb(scores))},
    )
    assert await broken_rows(chain) == []


@pytest.mark.parametrize("row", [3, 5, 6, 10, 11, ROWS])
@pytest.mark.parametrize("change", ["symbol", "json"])
async def test_a_changed_row_is_named(chain, row: int, change: str) -> None:
    """3 is inside a batch; 5 and 6, 10 and 11, are either side of an edge."""
    new = as_jsonb({**SCORES, "final": -0.03})
    await chain.execute(sa.text(
        "UPDATE predictions SET symbol = 'HACKED' WHERE id = :id"
        if change == "symbol" else
        "UPDATE predictions SET layer_scores = :v WHERE id = :id"
    ), {"id": row} if change == "symbol" else {"id": row, "v": json.dumps(new)})
    assert await broken_rows(chain) == [row]


async def test_a_changed_trap_is_named(chain) -> None:
    """Many key orders are tried on a trap; none may excuse another value."""
    new = as_jsonb(SCORES)
    new["traps_fired"][0]["evidence"]["a"] = 3
    await chain.execute(
        sa.text("UPDATE predictions SET layer_scores = :v WHERE id = 5"),
        {"v": json.dumps(new)},
    )
    assert await broken_rows(chain) == [5]


@pytest.mark.parametrize("gone", [3, 5, 6, 11])
async def test_a_deleted_row_breaks_the_link_after_it(chain, gone: int) -> None:
    """With 6 gone the second batch starts at 7, so the broken link is across
    the edge: only the hash carried from the batch before can show it."""
    await chain.execute(sa.text("DELETE FROM predictions WHERE id = :id"), {"id": gone})
    assert await broken_rows(chain) == [gone + 1]


async def test_a_forged_link_across_an_edge_is_named(chain) -> None:
    await chain.execute(sa.text(
        "UPDATE predictions SET prev_hash = "
        "(SELECT row_hash FROM predictions WHERE id = 4) WHERE id = 6"
    ))
    assert await broken_rows(chain) == [6]


async def test_the_first_row_must_start_the_chain(chain) -> None:
    await chain.execute(sa.text("DELETE FROM predictions WHERE id = 1"))
    assert await broken_rows(chain) == [2]


async def test_many_breaks_are_counted_and_the_first_few_kept(chain) -> None:
    await chain.execute(sa.text("UPDATE predictions SET symbol = 'X' WHERE id > 2"))
    r = await verify_chain(chain, "predictions", batch_rows=BATCH)
    assert r.broken == ROWS - 2
    assert [v.row_id for v in r.violations] == list(range(3, 3 + KEEP_VIOLATIONS))


async def test_it_holds_one_batch_and_hashes_off_the_event_loop(
    chain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sizes: list[int] = []
    real = audit_verify._Walk.check

    def check(self, rows: list[dict[str, Any]]) -> None:
        assert threading.current_thread() is not threading.main_thread()
        sizes.append(len(rows))
        real(self, rows)

    monkeypatch.setattr(audit_verify._Walk, "check", check)
    await verify_chain(chain, "predictions", batch_rows=BATCH)
    assert sizes == [5, 5, 2]


async def test_rows_added_during_the_run_wait_for_the_next(
    chain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real, grew = chain.execute, False

    async def execute(stmt: Any, *a: Any, **k: Any) -> Any:
        nonlocal grew
        if "LIMIT :n" in str(stmt) and not grew:
            grew = True
            await insert_with_chain(chain, "predictions", {"symbol": "NEW"})
        return await real(stmt, *a, **k)

    monkeypatch.setattr(chain, "execute", execute)
    r = await verify_chain(chain, "predictions", batch_rows=BATCH)
    assert grew and (r.ok, r.last_id) == (True, ROWS)
