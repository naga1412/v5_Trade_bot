"""How often would a bar clear the score gate, 1h against 15m? Bar by bar.

Runs production's own layer, trap and aggregation code on public klines, on
both lanes, every bar. Nothing is reimplemented except the +0.10 / -0.15
Layer-2 adjustment, which mirrors entry_quality._check_min_score.

1h is the CALIBRATION. Production's answer there is known, and a 15m figure
is read only if 1h reproduces it. The tolerance was fixed before the first
run: docs/superpowers/decisions/2026-12-10-15m-bar-by-bar-replay-result.md

Local only: it reads public market data and no database.

    python scripts/replay_lane_bars.py --end 2026-12-10T16:00:00Z --out rows.json
    python scripts/replay_lane_bars.py --load rows.json

About 16 minutes for 24 symbols on 6 cores.
"""
from __future__ import annotations

import argparse
import json
import random
import urllib.error
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

# Spot fleet symbols with rows throughout the calibration window.
CORE = ("BTC ETH SOL BNB XRP DOGE LINK LTC AVAX BCH UNI ARB ENA DOT FIL NEAR "
        "TAO TRX AAVE SUI INJ ZEC PAXG ONDO").split()
# Fleet symbols outside CORE, to test whether CORE's ratio carries.
REST = ("PUMP XLM QNT ZRO WLD HBAR APT ASTER PENGU XPL ETHFI OP STRK TIA JUP "
        "WLFI ICP PEPE").split()
SECONDS = {"1h": 3600, "15m": 900}
WARMUP_BARS = 1010
BUFFER_BARS = 504  # what live_prediction holds
DAYS = 30
DEDUP_S = 12 * 3600
BOOST, PENALTY, MIN_CONF = 0.10, 0.15, 0.6
# Production's 1h share of bars at |final_score| >= T, same symbols and
# window, with the tolerance fixed before the run.
CALIBRATION = {0.36: (0.02482, 0.10), 0.44: (0.00360, 0.25)}

Row = tuple[str, str, int, float, float, str, str, float]
# (symbol, timeframe, bar-open epoch, score before traps, score after,
#  direction, layer-2 direction, layer-2 confidence)


def klines(sym: str, tf: str, start: int, end: int) -> list[list[float]]:
    from app.data.bar_fetch import resolve_klines_url

    # Spot, or futures for a pair spot does not trade: it refuses some, and for
    # a ticker it has delisted it answers with no bars. Neither having them
    # raises, because "no bars" would read as "no signals".
    need = (end - start) // SECONDS[tf]
    for market in ("established_top20", "futures_poll"):
        out = _bars(resolve_klines_url(market), sym, tf, start, end)
        if sum(start <= r[0] // 1000 < end for r in out) >= need:
            return out
    raise RuntimeError(f"{sym}/{tf}: fewer than the {need} bars asked for")


def _bars(base: str, sym: str, tf: str, start: int, end: int) -> list[list[float]]:
    out: list[list[float]] = []
    t = (start - WARMUP_BARS * SECONDS[tf]) * 1000
    while t <= end * 1000:
        url = (f"{base}?symbol={sym}USDT&interval={tf}&startTime={t}"
               f"&endTime={end * 1000}&limit=1000")
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                rows = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code != 400:
                raise
            return []
        if not rows:
            break
        out += [[r[0], *map(float, r[1:6])] for r in rows]
        t = rows[-1][0] + SECONDS[tf] * 1000
        if len(rows) < 1000:
            break
    return out


def replay(job: tuple[str, str, int, int]) -> list[Row]:
    sym, tf, start, end = job
    import pandas as pd

    from app.core.scoring.aggregator import aggregate
    from app.core.scoring.layer1_macro import score as l1
    from app.core.scoring.layer2_patterns import PatternStatsLookup
    from app.core.scoring.layer2_patterns import score as l2
    from app.core.scoring.layer3_momentum import score as l3
    from app.core.scoring.layer4_smc import score as l4
    from app.core.scoring.layer5_volume import score as l5
    from app.core.scoring.layer6_micro import score as l6
    from app.core.scoring.run_traps import check_all_traps
    from app.core.scoring.traps.base import TrapContext

    df = pd.DataFrame(klines(sym, tf, start, end),
                      columns=["ts", "open", "high", "low", "close", "volume"])
    df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    df = df.set_index("ts")
    # Flat pattern weights on both lanes. At 15m production uses fitted ones;
    # their measured effect on final_score is at most 0.021. Layer-2
    # CONFIDENCE, which drives the boost, does not depend on them.
    stats = PatternStatsLookup(by_pattern={})
    out: list[Row] = []
    for i, ts in enumerate(df.index):
        epoch = int(ts.timestamp())
        if not start <= epoch < end:
            continue
        bars = df.iloc[max(0, i - BUFFER_BARS + 1): i + 1]
        last = len(bars) - 1
        layers: dict[int, Any] = dict.fromkeys(range(1, 11))
        layers[1], layers[3], layers[4] = l1(bars), l3(bars), l4(bars)
        layers[5], layers[6] = l5(bars), l6(bars)
        layers[2] = l2(bars, current_idx=last, stats=stats)
        raw = aggregate(layers)
        fires = check_all_traps(
            bars=bars, current_idx=last, layer_scores=layers,
            proposed_direction=raw.direction,
            context=TrapContext(symbol=f"{sym}/USDT", timeframe=tf))
        fin = aggregate(layers, trap_fires=[None] * len(list(fires)))
        out.append((sym, tf, epoch, round(raw.score, 5), round(fin.score, 5),
                    fin.direction.value, layers[2].direction.value,
                    round(layers[2].confidence, 4)))
    return out


def gate_score(r: Row) -> float:
    """What the bar is compared with: |final_score|, Layer 2 applied."""
    m = abs(r[4])
    if r[7] >= MIN_CONF:
        if r[6] == r[5]:
            return min(1.0, m + BOOST)
        if r[6] != "NEUTRAL":
            return max(-1.0, m - PENALTY)
    return m


def episodes(rows: list[Row], tf: str, bar: float) -> list[tuple[str, int, str]]:
    """Cards the bar and the 12h (symbol, direction) dedup would let out.

    The regime and MTF gates are not applied, on either lane.
    """
    last: dict[tuple[str, str], int] = {}
    out = []
    mine = [r for r in rows if r[1] == tf and r[5] != "NEUTRAL" and gate_score(r) >= bar]
    for r in sorted(mine, key=lambda r: r[2]):
        key, close = (r[0], r[5]), r[2] + SECONDS[tf]
        if close - last.get(key, -DEDUP_S) < DEDUP_S:
            continue
        last[key] = close
        out.append((r[0], close, r[5]))
    return out


def report(rows: list[Row]) -> None:
    syms = sorted({r[0] for r in rows})
    passed = True
    if not set(syms) <= set(CORE):
        print("No calibration: production's shares below are for the CORE symbols only.")
    for t, (prod, tol) in CALIBRATION.items() if set(syms) <= set(CORE) else ():
        h = [r for r in rows if r[1] == "1h"]
        share = sum(abs(r[4]) >= t for r in h) / len(h)
        good = abs(share / prod - 1) <= tol
        passed = passed and good
        print(f"1h share of {len(h)} bars at |final_score| >= {t}: {share:.3%} against production's "
              f"{prod:.3%} ({share / prod - 1:+.1%}, limit {tol:.0%}) {'PASS' if good else 'FAIL'}")
    if not passed:
        print("CALIBRATION FAILED on these symbols: no 15m figure may be read from this run.")
    base = episodes(rows, "1h", 0.36)
    print(f"1h@0.36: {len(base) / DAYS:.2f} a day over {len(syms)} symbols")
    rnd = random.Random(7)
    for bar in (0.36, 0.40, 0.44, 0.46, 0.48, 0.50, 0.52):
        e = episodes(rows, "15m", bar)
        ratios = []
        for _ in range(2000):
            pick = [rnd.choice(syms) for _ in syms]
            den = sum(sum(x[0] == s for x in base) for s in pick)
            ratios.append(sum(sum(x[0] == s for x in e) for s in pick) / den if den else 0.0)
        ratios.sort()
        print(f"15m@{bar:.2f}: {len(e) / DAYS:6.2f} a day, {len(e) / len(base):.2f}x 1h@0.36 "
              f"(95% by symbol {ratios[50]:.2f}-{ratios[1949]:.2f})")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--end", help="last bar-open, exclusive, e.g. 2026-12-10T16:00:00Z")
    ap.add_argument("--set", choices=("core", "rest"), default="core")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--load", type=Path, help="re-read a saved run")
    a = ap.parse_args()
    if a.load:
        # Runs saved before this script was committed carry a ninth field.
        report([tuple(r[:8]) for r in json.loads(a.load.read_text())])  # type: ignore[misc]
        return
    from datetime import datetime

    end = int(datetime.fromisoformat(a.end.replace("Z", "+00:00")).timestamp())
    jobs = [(s, tf, end - DAYS * 86400, end)
            for tf in SECONDS for s in (CORE if a.set == "core" else REST)]
    rows: list[Row] = []
    with ProcessPoolExecutor(6) as ex:
        for part in ex.map(replay, jobs):
            rows += part
    if a.out:
        a.out.write_text(json.dumps(rows))
    report(rows)


if __name__ == "__main__":
    main()
