"""Hash a stored row the way its writer hashed it.

The writer hashes the JSON text it sends. Postgres does not keep that text: a
JSONB column comes back with its keys reordered, -0.0 as 0 and 1e+16 as an
integer. Hashing what comes back therefore calls every row with a JSON column
broken, whatever is stored in it.

This rebuilds the text, trying each form the writers have used, likeliest
first. SHA-256 settles it: if one gives the stored hash, the content is what
was written, and a changed value matches none of them. On 12 December 2026 all
293,661 rows then stored came out right, back to the first in May.

A writer that adds a JSON key must add it below, in the order it writes it.
"""
from __future__ import annotations

import ast
import functools
import itertools
import json
import pathlib
from collections.abc import Collection, Iterator
from typing import Any

from app.db.audit import HASH_PAYLOAD_COLUMNS, compute_row_hash

JSON_COLUMNS: dict[str, tuple[str, ...]] = {
    "predictions": ("layer_scores",),
    "shadow_trades": ("layer_scores",),
    "live_trades": ("reasoning",),
    "paper_trades": ("reasoning",),
    "brain_decisions": ("observation", "action_logits"),
    "mode_change_log": ("gate_snapshot",),
}
# Hashed on live_trades until May 2026.
ONCE_HASHED: dict[str, tuple[str, ...]] = {"live_trades": ("binance_order_id",)}

_LAYER = ("direction", "strength", "confidence", "notes")
_EXTRAS = (
    "traps_fired", "static_score", "brain_adjust", "trap_factor",
    "news_multiplier", "direction_penalty", "final", "tier", "features",
)
_FEATURES = ("ls_account_ratio", "taker_buy_sell_ratio", "oi_4h_delta", "oi_24h_delta")
_TRAP = ("trap_id", "severity", "side", "reason", "evidence")
_GHOST = (
    "ghost_open", "ghost_high", "ghost_low", "ghost_close", "ghost_p5_low",
    "ghost_p95_high", "ghost_uncertainty", "model_checkpoint_id",
)

# Until 22 May 2026 rows written at the same moment took the same prev_hash.
# The links were repaired then and the hashes left as they were, so a row this
# old may have been hashed on the row_hash of one of the EARLIER rows before it.
RELINKED: dict[str, int] = {"predictions": 8000, "shadow_trades": 600}
EARLIER = 100
_EARLIER_FORMS = 40


@functools.cache
def _evidence_orders() -> dict[frozenset[str], tuple[str, ...]]:
    """The key order of every trap's `evidence={...}`, read from the code."""
    found: dict[frozenset[str], tuple[str, ...]] = {}
    traps = pathlib.Path(__file__).resolve().parents[1] / "core" / "scoring" / "traps"
    for path in sorted(traps.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf8"))):
            if (isinstance(node, ast.keyword) and node.arg == "evidence"
                    and isinstance(node.value, ast.Dict)):
                keys = tuple(
                    k.value for k in node.value.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                )
                found.setdefault(frozenset(keys), keys)
    return found


def _in_order(d: dict[str, Any], order: tuple[str, ...]) -> dict[str, Any]:
    return {**{k: d[k] for k in order if k in d},
            **{k: v for k, v in d.items() if k not in order}}


def _as_written(scores: dict[str, Any]) -> dict[str, Any]:
    """layer_scores with its keys in the order the code wrote them."""
    out: dict[str, Any] = {}
    for k in sorted((k for k in scores if k.isdigit()), key=int):
        v = scores[k]
        out[k] = _in_order(v, _LAYER) if isinstance(v, dict) else v
    rest = _in_order({k: v for k, v in scores.items() if not k.isdigit()}, _EXTRAS)
    if isinstance(rest.get("traps_fired"), list):
        traps = []
        for fired in rest["traps_fired"]:
            if isinstance(fired, dict):
                fired = _in_order(fired, _TRAP)
                ev = fired.get("evidence")
                if isinstance(ev, dict):
                    order = _evidence_orders().get(frozenset(ev), ())
                    fired["evidence"] = _in_order(ev, order)
            traps.append(fired)
        rest["traps_fired"] = traps
    if isinstance(rest.get("features"), dict):
        rest["features"] = _in_order(rest["features"], _FEATURES)
    out.update(rest)
    return out


def _big(n: str) -> int | float:
    """1e+16 is stored as 10000000000000000; only a float prints it as 1e+16."""
    return float(n) if len(n.lstrip("-")) > 16 else int(n)


def _zero_variants(scores: dict[str, Any]) -> Iterator[dict[str, Any]]:
    spots = [k for k in ("static_score", "final", "brain_adjust") if scores.get(k) == 0]
    layers = [k for k, v in scores.items()
              if isinstance(v, dict) and v.get("strength") == 0]
    for pick in itertools.product((0.0, -0.0), repeat=len(spots)):
        yield {**scores, **dict(zip(spots, pick, strict=True))}
    for k in layers:
        yield {**scores, k: {**scores[k], "strength": -0.0}}


def _evidence_variants(scores: dict[str, Any]) -> Iterator[dict[str, Any]]:
    traps = scores.get("traps_fired")
    if not isinstance(traps, list) or not all(isinstance(f, dict) for f in traps):
        return
    options = []
    for f in traps:
        ev = f.get("evidence") or {}
        options.append(list(itertools.permutations(ev)) if len(ev) <= 5 else [tuple(ev)])
    for pick in itertools.islice(itertools.product(*options), 3000):
        yield {**scores, "traps_fired": [
            {**f, "evidence": {k: f["evidence"][k] for k in order}} if order else f
            for f, order in zip(traps, pick, strict=True)
        ]}


def _forms(table: str, row: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Every payload the writer could have hashed for this row, likeliest first."""
    base = {k: row[k] for k in HASH_PAYLOAD_COLUMNS[table] if k in row}
    if table == "predictions" and all(base.get(k) is None for k in _GHOST):
        base = {k: v for k, v in base.items() if k not in _GHOST}
    extra = {k: row[k] for k in ONCE_HASHED.get(table, ()) if k in row}
    cols = [c for c in JSON_COLUMNS.get(table, ()) if base.get(c) is not None]

    def once(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
        yield payload
        if extra:
            yield {**payload, **extra}

    # As stored: right when there is no JSON, and wherever the text is kept.
    yield from once(base)
    if not cols:
        return
    if table == "brain_decisions":
        yield {**base, **{
            c: json.dumps(json.loads(base[c]), separators=(",", ":")) for c in cols
        }}
        return
    col = cols[0]
    try:
        raw = json.loads(base[col], parse_int=_big)
    except ValueError:
        return
    if table in ("predictions", "shadow_trades") and isinstance(raw, dict):
        written = _as_written(raw)
        yield {**base, col: json.dumps(written)}
        iso = {k: v.isoformat() for k, v in base.items() if hasattr(v, "isoformat")}
        yield {**base, **iso, col: json.dumps(written)}
        yield {**base, col: json.dumps(raw)}
        for v in _zero_variants(written):
            yield {**base, col: json.dumps(v)}
        for v in _evidence_variants(written):
            yield {**base, col: json.dumps(v)}
        return
    orders = (
        [dict(p) for p in itertools.permutations(raw.items())]
        if isinstance(raw, dict) and len(raw) <= 7 else [raw]
    )
    for obj in orders:
        for seps in ((", ", ": "), (",", ":")):
            yield from once({**base, col: json.dumps(obj, separators=seps)})


def expected_hash(
    table: str, row: dict[str, Any], *,
    earlier: Collection[str] = (), forms: int | None = None,
) -> str:
    """The stored hash if this row's content reproduces it, else one that differs.

    ``row`` holds its JSON columns as text. ``earlier`` is the row_hash of the
    rows just before it. ``forms`` caps how many payloads are tried.
    """
    stored, first = row["row_hash"], ""
    for payload in itertools.islice(_forms(table, row), forms):
        h = compute_row_hash(row["prev_hash"], payload)
        if h == stored:
            return h
        first = first or h
    if row["id"] <= RELINKED.get(table, 0):
        for payload in itertools.islice(_forms(table, row), _EARLIER_FORMS):
            for prev in earlier:
                if compute_row_hash(prev, payload) == stored:
                    return str(stored)
    return first


__all__ = ["EARLIER", "JSON_COLUMNS", "ONCE_HASHED", "expected_hash"]
