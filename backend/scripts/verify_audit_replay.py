"""Can the stored records be trusted? Re-derive every row's hash and say.

READ-ONLY. For every row of every hash-chained table:

1. LINK: does its prev_hash equal the row_hash of the row before it, with the
   first row starting from the genesis hash? A deleted, inserted or reordered
   row breaks this.
2. CONTENT: does its content, as stored today, still produce its row_hash? A
   changed value breaks this.

The nightly verifier (app.db.audit_verify) does the same but hashes JSON
columns as Postgres gives them back, and Postgres does not keep the text it was
given: it reorders the keys. So it calls every row with a JSON column broken.
This puts the keys back in the order the writer used. SHA-256 settles it: if
the hash comes out right the content is what was written.

    python verify_audit_replay.py [rows per table, newest first; default all]
"""
from __future__ import annotations

import ast
import asyncio
import hashlib
import itertools
import json
import os
import pathlib
import sys
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Iterator
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.db.audit import GENESIS_HASH, HASH_PAYLOAD_COLUMNS  # noqa: E402

LAYER = ("direction", "strength", "confidence", "notes")
EXTRAS = (
    "traps_fired", "static_score", "brain_adjust", "trap_factor",
    "news_multiplier", "direction_penalty", "final", "tier", "features",
)
FEATURES = ("ls_account_ratio", "taker_buy_sell_ratio", "oi_4h_delta", "oi_24h_delta")
TRAP = ("trap_id", "severity", "side", "reason", "evidence")
GHOST = (
    "ghost_open", "ghost_high", "ghost_low", "ghost_close", "ghost_p5_low",
    "ghost_p95_high", "ghost_uncertainty", "model_checkpoint_id",
)
RELINKED = {"predictions": 8000, "shadow_trades": 600}
JSON_COLUMNS = {
    "predictions": ("layer_scores",),
    "shadow_trades": ("layer_scores",),
    "live_trades": ("reasoning",),
    "paper_trades": ("reasoning",),
    "brain_decisions": ("observation", "action_logits"),
    "mode_change_log": ("gate_snapshot",),
    "tax_events": (),
    "symbol_performance_snapshots": (),
}


def literal_orders(root: pathlib.Path) -> dict[frozenset[str], list[tuple[str, ...]]]:
    """The key order of every `evidence={...}` in the code."""
    found: dict[frozenset[str], list[tuple[str, ...]]] = defaultdict(list)
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf8"))):
            if (isinstance(node, ast.keyword) and node.arg == "evidence"
                    and isinstance(node.value, ast.Dict)):
                keys = tuple(
                    k.value for k in node.value.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                )
                if keys not in found[frozenset(keys)]:
                    found[frozenset(keys)].append(keys)
    return found


def in_order(d: dict[str, Any], order: tuple[str, ...]) -> dict[str, Any]:
    return {**{k: d[k] for k in order if k in d},
            **{k: v for k, v in d.items() if k not in order}}


def as_written(
    scores: dict[str, Any], orders: dict[frozenset[str], list[tuple[str, ...]]],
) -> dict[str, Any]:
    """layer_scores with its keys in the order the code wrote them."""
    out: dict[str, Any] = {}
    for k in sorted((k for k in scores if k.isdigit()), key=int):
        v = scores[k]
        out[k] = in_order(v, LAYER) if isinstance(v, dict) else v
    rest = in_order({k: v for k, v in scores.items() if not k.isdigit()}, EXTRAS)
    if isinstance(rest.get("traps_fired"), list):
        traps = []
        for f in rest["traps_fired"]:
            f = in_order(f, TRAP)
            ev = f.get("evidence")
            if isinstance(ev, dict):
                f["evidence"] = in_order(ev, (orders.get(frozenset(ev)) or [()])[0])
            traps.append(f)
        rest["traps_fired"] = traps
    if isinstance(rest.get("features"), dict):
        rest["features"] = in_order(rest["features"], FEATURES)
    out.update(rest)
    return out


def row_hash(prev: str, payload: dict[str, Any]) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256((prev + text).encode()).hexdigest()


def big(n: str) -> int | float:
    """1e+16 is stored as 10000000000000000; only a float prints it as 1e+16."""
    return float(n) if len(n.lstrip("-")) > 16 else int(n)


def zero_variants(scores: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Postgres has no -0.0 inside JSON, so one may have been lost."""
    spots = [k for k in ("static_score", "final", "brain_adjust") if scores.get(k) == 0]
    layers = [k for k, v in scores.items()
              if isinstance(v, dict) and v.get("strength") == 0]
    for pick in itertools.product((0.0, -0.0), repeat=len(spots)):
        yield {**scores, **dict(zip(spots, pick, strict=True))}
    for k in layers:
        yield {**scores, k: {**scores[k], "strength": -0.0}}


def evidence_variants(scores: dict[str, Any]) -> Iterator[dict[str, Any]]:
    traps = scores.get("traps_fired")
    if not isinstance(traps, list) or not traps:
        return
    options = []
    for f in traps:
        ev = f.get("evidence") or {}
        options.append(list(itertools.permutations(ev)) if len(ev) <= 5 else [tuple(ev)])
    for n, pick in enumerate(itertools.product(*options)):
        if n > 3000:
            return
        yield {**scores, "traps_fired": [
            {**f, "evidence": {k: f["evidence"][k] for k in order}}
            for f, order in zip(traps, pick, strict=True)
        ]}


def candidates(
    table: str, row: dict[str, Any],
    orders: dict[frozenset[str], list[tuple[str, ...]]],
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Every form the writer could have hashed this row in, likeliest first."""
    base = {k: row[k] for k in HASH_PAYLOAD_COLUMNS[table] if k in row}
    if table == "predictions" and all(base.get(k) is None for k in GHOST):
        base = {k: v for k, v in base.items() if k not in GHOST}
    cols = [c for c in JSON_COLUMNS[table] if base.get(c) is not None]
    if not cols:
        yield "plain", base
        if table == "live_trades":
            yield "plain, order id", {**base, "binance_order_id": row["binance_order_id"]}
        return
    if table == "brain_decisions":
        yield "list", {**base, **{
            c: json.dumps(json.loads(base[c]), separators=(",", ":")) for c in cols
        }}
        return
    col = cols[0]
    raw = json.loads(base[col], parse_int=big)
    if table in ("predictions", "shadow_trades") and isinstance(raw, dict):
        w = as_written(raw, orders)
        yield "writer order", {**base, col: json.dumps(w)}
        yield "database order", {**base, col: json.dumps(raw)}
        iso = {k: v.isoformat() for k, v in base.items() if hasattr(v, "isoformat")}
        yield "iso times", {**base, **iso, col: json.dumps(w)}
        for v in zero_variants(w):
            yield "minus zero", {**base, col: json.dumps(v)}
        for v in evidence_variants(w):
            yield "evidence order", {**base, col: json.dumps(v)}
        return
    for obj in (raw, *([dict(p) for p in itertools.permutations(raw.items())]
                       if isinstance(raw, dict) and len(raw) <= 7 else [])):
        for seps in ((", ", ": "), (",", ":")):
            text = json.dumps(obj, separators=seps)
            yield "json", {**base, col: text}
            if table == "live_trades":
                yield "json, order id", {
                    **base, col: text, "binance_order_id": row["binance_order_id"],
                }


def reproduces(
    table: str, row: dict[str, Any],
    orders: dict[frozenset[str], list[tuple[str, ...]]], tries: int | None = None,
    earlier: Iterable[str] = (),
) -> str | None:
    """How the row's stored hash was reproduced, or None if it was not."""
    for how, payload in itertools.islice(candidates(table, row, orders), tries):
        if row_hash(row["prev_hash"], payload) == row["row_hash"]:
            return how
        # Until 22 May 2026 rows written at the same moment took the same
        # prev_hash. The links were repaired then, the hashes left as they were.
        if row["id"] <= RELINKED.get(table, 0):
            for prev in earlier:
                if row_hash(prev, payload) == row["row_hash"]:
                    return how + ", link repaired in May"
    return None


async def check_table(conn: Any, table: str, orders: Any, limit: int | None) -> bool:
    import sqlalchemy as sa

    cols = [r[0] for r in (await conn.execute(sa.text(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = :t ORDER BY ordinal_position"), {"t": table})).all()]
    if not cols:
        print(f"\n{table}: NOT CHECKED, no such table")
        return False
    select = ", ".join(f"{c}::text AS {c}" if c in JSON_COLUMNS[table] else c for c in cols)
    where = f"WHERE id > (SELECT max(id) FROM {table}) - {limit}" if limit else ""
    prev = None if limit else GENESIS_HASH
    n, links, how = 0, 0, Counter()
    earlier: deque[str] = deque([GENESIS_HASH], maxlen=100)
    bad: list[int] = []
    samples: list[dict[str, Any]] = []
    months: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    stamp = next((c for c in ("closed_at", "ts", "computed_at", "opened_at", "changed_at")
                  if c in cols), None)
    result = await conn.stream(
        sa.text(f"SELECT {select} FROM {table} {where} ORDER BY id"),
        execution_options={"yield_per": 500},
    )
    async for r in result:
        row = dict(r._mapping)
        n += 1
        if prev is not None and row["prev_hash"] != prev:
            links += 1
            print(f"  BROKEN LINK before id {row['id']}")
        prev = row["row_hash"]
        # Once many rows fail, the recipe is wrong: stop trying the slow forms.
        ok = reproduces(table, row, orders, 3 if len(bad) > 300 else None, earlier)
        earlier.append(row["row_hash"])
        month = str(row.get(stamp) or row.get("opened_at"))[:7]
        months[month][0] += 1
        if ok:
            how[ok] += 1
        else:
            months[month][1] += 1
            bad.append(row["id"])
            if len(samples) < 3 or len(bad) % 1000 == 0:
                samples.append(row)
    print(f"\n{table}: {n} rows, {links} broken links, {len(bad)} whose content does "
          f"not reproduce its hash")
    print("  reproduced as:", dict(how))
    for m, (total, b) in sorted(months.items()):
        print(f"  {m}: {total} rows, {b} not reproduced")
    if bad:
        print("  not reproduced, ids:", bad[0], "to", bad[-1], bad[:60])
        for row in samples[:8]:
            print("   ", json.dumps(row, default=str)[:1500])
    return not links and not bad


async def main() -> int:
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import create_async_engine

    limit = int(sys.argv[1]) if len(sys.argv) > 1 else None
    orders = literal_orders(pathlib.Path(__file__).resolve().parents[1] / "app")
    engine = create_async_engine(os.environ["DATABASE_URL"])
    good = True
    async with engine.connect() as conn:
        await conn.execute(sa.text("SET TRANSACTION READ ONLY"))
        for table in HASH_PAYLOAD_COLUMNS:
            good &= await check_table(conn, table, orders, limit)
    await engine.dispose()
    print("\nINTACT: every row links and reproduces its hash" if good
          else "\nNOT ATTESTED: see above")
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
