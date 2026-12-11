"""Trigger 1: is 15m sending too many cards for the day it is having?

More than 40 cards a day is not by itself a fault. In the replay of 82 days to
9 December 2026, 0.48 passes 40 on about a third of days with nothing wrong,
and on 41% of them when the market is neutral. What separates a busy market
from a broken lane is the 1h lane: on a busy day it would have been busy too.

So the trigger is cards / (what 1h would have sent the same day), and it fires
above 1.5 on a day with more than 40 cards. Ordinary days do that 1.3% of the
time.

Local only. It reads public market data and no database, so it is given the
card count, and a file of the hours in which live scored each pair: one line a
pair, tab-separated, as this prints them (from 12 hours before --start).

    SELECT symbol, string_agg(DISTINCT (extract(epoch FROM ts)::bigint / 3600)::text, ',')
    FROM predictions WHERE symbol LIKE '%/%' AND timeframe = '15m'
      AND ts >= '2026-12-13 12:00Z' AND ts < '2026-12-15 00:00Z' GROUP BY symbol

    python scripts/lane_share.py --start 2026-12-14T00:00:00Z --cards 43 \\
        --regime neutral --scored hours.tsv

About a minute for 47 pairs.
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.lane_readback import VOLUME_LOOK_PER_DAY  # noqa: E402
from scripts.replay_lane_bars import DEDUP_S, Row, gate_score, replay  # noqa: E402

BAR_1H = 0.36
SHARE_TRIGGER = 1.5
# What live sends of what the replay says, at 1h.
LIVE_OF_REPLAY = 0.83
# entry_quality's REGIME_OPPOSITE_PATTERN_OVERRIDE.
PATTERN_OVERRIDE = 0.8
BLOCKED = {"bear": "LONG", "bull": "SHORT"}
DAY = 86400


def read_scored(text: str) -> dict[str, set[int]]:
    """{pair: the hours live scored it}. Ignores any line that is not a pair's."""
    out: dict[str, set[int]] = {}
    for line in text.splitlines():
        pair, _, hours = line.strip().partition("\t")
        if "/" in pair and hours:
            out[pair.split("/")[0]] = {int(h) for h in hours.split(",")}
    return out


def cards_1h(
    rows: list[Row], scored: dict[str, set[int]], regime: str, start: int, end: int,
) -> int:
    """Cards 1h would have sent in [start, end), by the replay."""
    last: dict[tuple[str, str], float] = {}
    n = 0
    for r in sorted(rows, key=lambda r: r[2]):
        side = r[5]
        if r[2] // 3600 not in scored[r[0]]:
            continue
        if side == "NEUTRAL" or gate_score(r) < BAR_1H:
            continue
        if side == BLOCKED.get(regime) and not (r[6] == side and r[7] >= PATTERN_OVERRIDE):
            continue
        close = r[2] + 3600
        if close - last.get((r[0], side), float("-inf")) < DEDUP_S:
            continue
        last[r[0], side] = close
        n += start <= close < end
    return n


def share_of_1h(cards: int, replayed_1h: int) -> float:
    return cards / (replayed_1h * LIVE_OF_REPLAY) if replayed_1h else float("inf")


def verdict(cards: int, replayed_1h: int) -> str:
    share = share_of_1h(cards, replayed_1h)
    says = f"{cards} cards, {share:.2f} times what 1h would have sent"
    if cards > VOLUME_LOOK_PER_DAY and share > SHARE_TRIGGER:
        return f"FIRED: {says} (limit {SHARE_TRIGGER}) -> RECOMMEND REVERT"
    return f"CLEAR: {says} (fires above {VOLUME_LOOK_PER_DAY} cards and {SHARE_TRIGGER})"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True, help="start of the 24 hours")
    ap.add_argument("--cards", required=True, type=int, help="15m cards live sent in them")
    ap.add_argument("--regime", required=True, choices=("bear", "neutral", "bull"))
    ap.add_argument("--scored", required=True, type=Path, help="the hours live scored each pair")
    a = ap.parse_args()
    start = int(datetime.fromisoformat(a.start.replace("Z", "+00:00")).timestamp())
    scored = read_scored(a.scored.read_text(encoding="utf8"))
    jobs = [(p, "1h", start - DEDUP_S, start + DAY) for p in sorted(scored)]
    with ProcessPoolExecutor() as ex:
        rows = [r for part in ex.map(replay, jobs) for r in part]
    n = cards_1h(rows, scored, a.regime, start, start + DAY)
    print(f"{len(scored)} pairs, 1h replay: {n} cards, so about {n * LIVE_OF_REPLAY:.0f} live")
    print(verdict(a.cards, n))


if __name__ == "__main__":
    main()
