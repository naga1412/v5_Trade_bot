#!/usr/bin/env python3
"""READ-ONLY: is the Telegram dedup gate eating FIRST crossings of new moves?

THE QUESTION. `TELEGRAM_DEDUP_COOLDOWN_HOURS=12.0` is keyed on
`(symbol, direction)` and suppresses ~60% of the signals that reach it. It
was built against repeat spam (2026-09-04). Nobody has asked how often it
suppresses the *first crossing of a new move* rather than a repeat of the
same one.

A suppressed signal 11h after the send that silenced it, on a symbol whose
price has moved 4% in between, is a NEW setup being dropped -- not a
duplicate. That distinction is invisible to a key of
`(symbol, direction)`, which is exactly the hypothesis under test.

HOW THE SUPPRESSOR IS IDENTIFIED. Not by parsing the gate's `detail`
string, but by RE-RUNNING THE GATE'S OWN QUERY: `MAX(sent_at)` from
`telegram_signals` for that `(symbol, direction)` strictly before the
suppressed decision. That is byte-for-byte the question
`_check_telegram_dedup` asked, so the reconstruction cannot drift from the
production predicate the way a regex over a formatted timedelta could.
The `detail` string is then used only as a CROSS-CHECK on a sample, and
disagreements are reported rather than smoothed over.

PRICES COME FROM BINANCE, because there is no in-DB source: the `ohlcv`
table exists with a sane schema and holds **0 rows** (verified
2026-11-14), and `predictions.ghost_*` is the L8 ConvLSTM FORECAST, not
the realised bar -- `layer8_convlstm.py:46` computes
`(ghost_close - current_close)/current_close`, so using it as a price
would be using a prediction as an observation.

One klines call per DISTINCT symbol covering the whole window, looked up
locally for every event -- not one call per event. At ~101 symbols that is
~101 requests instead of ~1,600.

ROUTING GOES THROUGH THE DEPLOYED RESOLVER (`fetch_bars_by_symbol`), not a
hardcoded endpoint, per the bar-fetch allowlist and the deploy_readback
rule: a forensic read that reimplements the routing verifies the
reimplementation. Symbols the resolver cannot place are COUNTED and
reported, never silently dropped.

Exits 0 whether or not it finds something. A finding is not a malfunction.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

WINDOW_DAYS = 30
TIMEFRAME = "1h"
# Materiality thresholds for the price move between suppressor and
# suppressed. Reported as a DISTRIBUTION as well, so the headline does not
# depend on any one of these -- these are reporting cuts, not a test.
MOVE_CUTS = (0.5, 1.0, 2.0, 4.0)
# "Quiet period" for part (c). Stated rather than implied: a suppressed
# signal counts as opening a NEW EPISODE if this symbol+direction had no
# dispatch decision of ANY outcome in the N hours before the SUPPRESSING
# send. 24h is two cooldown windows -- long enough that the prior send was
# not itself part of an ongoing burst.
QUIET_HOURS = 24


def _pct(vals: list[float], q: float) -> float:
    """Nearest-rank percentile. No interpolation, no numpy dependency."""
    if not vals:
        return float("nan")
    s = sorted(vals)
    i = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return s[i]


def _hist(vals: list[float], edges: tuple[float, ...]) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    prev = None
    for e in edges:
        n = sum(1 for v in vals if (prev is None or v >= prev) and v < e)
        out.append((f"<{e:g}" if prev is None else f"{prev:g}-{e:g}", n))
        prev = e
    out.append((f">={edges[-1]:g}", sum(1 for v in vals if v >= edges[-1])))
    return out


async def main() -> int:
    import datetime as dt

    import httpx
    import sqlalchemy as sa

    from app.data.bar_fetch import UnresolvedMarket, fetch_bars_by_symbol
    from app.db.session import get_session_factory
    from app.shadow.cohort_cache import refresh_futures_only_cache

    now = dt.datetime.now(dt.timezone.utc)
    print("=" * 74)
    print("DEDUP FIRST-CROSSING AUDIT -- read-only")
    print("=" * 74)
    print(f"as-of (UTC)    : {now.isoformat(timespec='seconds')}")
    print(f"window         : {WINDOW_DAYS}d, timeframe={TIMEFRAME}, all cohorts")
    print("suppressor     : MAX(telegram_signals.sent_at) < decision, "
          "same (symbol, direction) -- the gate's own query")
    print("prices         : Binance klines via the deployed resolver "
          "(ohlcv table is EMPTY; ghost_* is a forecast)")
    print()

    # THE CACHES MUST BE WARMED EXPLICITLY, and the first run of this
    # script is why. `docker compose exec -T backend python -` starts a
    # FRESH interpreter inside the container -- it does not attach to the
    # running app -- so `app.shadow.cohort_cache`'s module-level sets are
    # all None and `futures_only_refresh` has never run in this process.
    # Every one of 101 symbols raised UnresolvedMarket and the audit
    # reported `priced=0`.
    #
    # That it reported ZERO PRICED rather than "no symbol moved" is the
    # only reason the bug was visible. Had unpriced events defaulted to a
    # 0% move, the audit would have concluded "dedup suppresses nothing
    # that had moved" -- the exact wrong answer, delivered confidently.
    # Counting the excluded population is what made it fail loudly.
    #
    # Calling the DEPLOYED refresher rather than fetching listings here:
    # it populates all the cache sets from the deployed
    # fetch_market_listings_full, so routing still goes through the real
    # resolver on real listing data.
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as warm_http:
        warmed = await refresh_futures_only_cache(warm_http)
    if warmed is None:
        print("FATAL: could not warm the listing caches -- every symbol "
              "would be UnresolvedMarket and section (a) would be empty. "
              "Not proceeding with an audit that cannot price anything.")
        return 1
    print(f"listing caches warmed: {len(warmed)} futures-only symbols")
    print()

    session_factory = get_session_factory()
    async with session_factory() as session:
        # Every suppressed decision, with the suppressing send found by
        # re-running the gate's predicate as a LATERAL -- one pass, no
        # per-row round trip.
        rows = (await session.execute(sa.text(
            "SELECT d.id, d.symbol, d.direction, d.ts, d.created_at, "
            "       d.final_score, d.detail, s.last_sent_at, "
            "       q.prior_any_at "
            "FROM dispatch_decisions d "
            "LEFT JOIN LATERAL ("
            "  SELECT MAX(t.sent_at) AS last_sent_at FROM telegram_signals t "
            "  WHERE t.symbol = d.symbol AND t.direction = d.direction "
            "    AND t.sent_at < d.created_at"
            ") s ON TRUE "
            "LEFT JOIN LATERAL ("
            "  SELECT MAX(p.created_at) AS prior_any_at "
            "  FROM dispatch_decisions p "
            "  WHERE p.symbol = d.symbol AND p.direction = d.direction "
            "    AND p.created_at < s.last_sent_at"
            ") q ON TRUE "
            "WHERE d.outcome = 'suppressed_telegram_dedup' "
            f"  AND d.timeframe = '{TIMEFRAME}' "
            f"  AND d.created_at > now() - interval '{WINDOW_DAYS} days' "
            "ORDER BY d.created_at"
        ))).all()

        sent_n = (await session.execute(sa.text(
            "SELECT count(*) FROM dispatch_decisions "
            "WHERE outcome = 'sent_telegram' "
            f"  AND timeframe = '{TIMEFRAME}' "
            f"  AND created_at > now() - interval '{WINDOW_DAYS} days'"
        ))).scalar_one()

    print(f"suppressed rows: {len(rows)}")
    print(f"sent rows      : {sent_n}")
    denom = len(rows) + sent_n
    if denom:
        print(f"suppressed share of signals REACHING the gate: "
              f"{100.0 * len(rows) / denom:.1f}%  (n={denom})")
    print()
    if not rows:
        print("no suppressed decisions in window -- nothing to measure")
        return 0

    symbols = sorted({r.symbol for r in rows})
    print(f"distinct symbols: {len(symbols)}")

    # ---- prices: ONE call per symbol, local lookup per event ------------
    # 30d of 1h bars is 720; limit 750 covers the window with slack and
    # stays under Binance's 1000 cap.
    bars: dict[str, list[tuple[dt.datetime, float]]] = {}
    unresolved: list[str] = []
    errored: list[str] = []
    print(f"fetching {TIMEFRAME} klines for {len(symbols)} symbols ...",
          flush=True)
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as http:
        sem = asyncio.Semaphore(5)

        async def one(sym: str) -> None:
            async with sem:
                try:
                    cs = await fetch_bars_by_symbol(
                        sym, TIMEFRAME, http=http, limit=750,
                    )
                    bars[sym] = [(c.ts, c.close) for c in cs]
                except UnresolvedMarket:
                    unresolved.append(sym)
                except Exception as e:  # noqa: BLE001
                    errored.append(f"{sym}: {type(e).__name__}")

        done = 0
        for i in range(0, len(symbols), 20):
            chunk = symbols[i:i + 20]
            await asyncio.gather(*[one(s) for s in chunk])
            done += len(chunk)
            print(f"  ... {done}/{len(symbols)}", flush=True)

    print(f"  priced={len(bars)} unresolved={len(unresolved)} "
          f"errored={len(errored)}")
    if unresolved:
        print(f"  UNRESOLVED (no price, excluded from (a)): "
              f"{', '.join(sorted(unresolved)[:12])}")
    if errored:
        print(f"  ERRORED   (no price, excluded from (a)): "
              f"{', '.join(errored[:12])}")
    print()

    def close_at(sym: str, when: dt.datetime) -> float | None:
        """Close of the last bar whose OPEN is <= when. No lookahead."""
        series = bars.get(sym)
        if not series:
            return None
        best: float | None = None
        for ts, c in series:
            if ts <= when:
                best = c
            else:
                break
        return best

    # ---- assemble per-event records ------------------------------------
    gaps_h: list[float] = []
    moves_abs: list[float] = []
    moves_signed: list[float] = []
    no_suppressor = 0
    unpriced = 0
    new_episode = 0
    new_episode_moved: dict[float, int] = {c: 0 for c in MOVE_CUTS}
    moved_counts: dict[float, int] = {c: 0 for c in MOVE_CUTS}
    detail_checked = 0
    detail_disagree = 0
    worst: list[tuple[float, float, str, str, str]] = []
    signed_by_sym: list[tuple[float, str]] = []

    for r in rows:
        if r.last_sent_at is None:
            # The gate suppressed but no prior send is findable now. Counted,
            # never silently skipped -- it would mean the reconstruction and
            # the production predicate disagree.
            no_suppressor += 1
            continue
        last = r.last_sent_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=dt.timezone.utc)
        gap = (r.created_at - last).total_seconds() / 3600.0
        gaps_h.append(gap)

        # Cross-check the reconstruction against the gate's own string.
        if r.detail and " ago," in r.detail:
            detail_checked += 1
            # "telegram_dedup: SYM DIR sent H:MM:SS.ffffff ago, ..."
            try:
                frag = r.detail.split("sent ", 1)[1].split(" ago,", 1)[0]
                if "day" in frag:
                    d_part, t_part = frag.split(", ")
                    days = float(d_part.split()[0])
                else:
                    days, t_part = 0.0, frag
                hh, mm, ss = t_part.split(":")
                stated = days * 24 + float(hh) + float(mm) / 60 + float(ss) / 3600
                if abs(stated - gap) > 0.05:  # 3 minutes
                    detail_disagree += 1
            except (IndexError, ValueError):
                detail_disagree += 1

        p_then = close_at(r.symbol, last)
        p_now = close_at(r.symbol, r.created_at)
        if p_then is None or p_now is None or p_then <= 0:
            unpriced += 1
            move_abs = move_signed = None
        else:
            move_signed = (p_now - p_then) / p_then * 100.0
            if (r.direction or "").upper() == "SHORT":
                move_signed = -move_signed
            move_abs = abs(move_signed)
            moves_abs.append(move_abs)
            moves_signed.append(move_signed)
            for c in MOVE_CUTS:
                if move_abs >= c:
                    moved_counts[c] += 1

        # (c) new episode: nothing for this symbol+direction in the
        # QUIET_HOURS before the SUPPRESSING send.
        is_new = (
            r.prior_any_at is None
            or (last - r.prior_any_at).total_seconds() / 3600.0 >= QUIET_HOURS
        )
        if is_new:
            new_episode += 1
            if move_abs is not None:
                for c in MOVE_CUTS:
                    if move_abs >= c:
                        new_episode_moved[c] += 1

        if move_abs is not None:
            signed_by_sym.append((move_signed, r.symbol))
            worst.append((move_abs, gap, r.symbol, r.direction or "?",
                          r.created_at.isoformat(timespec="minutes")))

    n_paired = len(gaps_h)
    print("-" * 74)
    print("(a) GAP TO THE SUPPRESSING SEND, AND PRICE MOVE OVER THAT GAP")
    print("-" * 74)
    print(f"  paired with a suppressor : {n_paired} of {len(rows)}")
    print(f"  no findable suppressor   : {no_suppressor}"
          f"   <-- reconstruction vs production disagreement if > 0")
    print(f"  detail-string cross-check: {detail_checked} parsed, "
          f"{detail_disagree} disagree by >3min")
    print(f"  priced                   : {len(moves_abs)} "
          f"(unpriced {unpriced})")
    if gaps_h:
        print(f"  gap hours  median={_pct(gaps_h,0.5):.2f}  "
              f"p25={_pct(gaps_h,0.25):.2f}  p75={_pct(gaps_h,0.75):.2f}  "
              f"p90={_pct(gaps_h,0.9):.2f}  max={max(gaps_h):.2f}")
    if moves_abs:
        print(f"  |move| %   median={_pct(moves_abs,0.5):.2f}  "
              f"p75={_pct(moves_abs,0.75):.2f}  p90={_pct(moves_abs,0.9):.2f}  "
              f"max={max(moves_abs):.2f}")
        print(f"  signed move (toward the signal's direction) "
              f"median={_pct(moves_signed,0.5):+.2f}%  "
              f"mean={sum(moves_signed)/len(moves_signed):+.2f}%")
        print()
        print("  suppressed signals whose price had ALREADY moved by >= X:")
        for c in MOVE_CUTS:
            n = moved_counts[c]
            print(f"    >= {c:>4.1f}% : {n:5d}  "
                  f"({100.0*n/len(moves_abs):5.1f}% of priced)")

        # THE SIGN IS THE WHOLE INTERPRETATION, and it is not optional.
        # "The price moved 4%" is evidence of a NEW move only if it moved
        # AGAINST the signal and then re-crossed -- a pullback and a fresh
        # setup. If it moved WITH the signal, the move was already running
        # and a new card is a LATER, WORSE entry on the same move, which
        # is a chase that the gate arguably SHOULD suppress. Reporting
        # |move| alone cannot tell those apart and would let a chase be
        # read as a silenced opportunity.
        against = [m for m in moves_signed if m < 0]
        with_dir = [m for m in moves_signed if m >= 0]
        print()
        print("  SPLIT BY SIGN (relative to the signal's own direction):")
        print(f"    WITH the signal (already running -> a CHASE) : "
              f"{len(with_dir):5d} ({100.0*len(with_dir)/len(moves_signed):5.1f}%)")
        print(f"    AGAINST it (pullback -> a GENUINELY NEW setup): "
              f"{len(against):5d} ({100.0*len(against)/len(moves_signed):5.1f}%)")
        if against:
            av = [abs(m) for m in against]
            print(f"      against-move |%|  median={_pct(av,0.5):.2f}  "
                  f"p90={_pct(av,0.9):.2f}  max={max(av):.2f}")
            for c in MOVE_CUTS:
                n = sum(1 for m in av if m >= c)
                print(f"      pulled back >= {c:>4.1f}% then re-crossed : "
                      f"{n:5d} ({100.0*n/len(moves_signed):5.1f}% of priced)")

        # SYMBOL CONCENTRATION. The universe self-selects newly-listed
        # meme coins, so a handful of pump days can carry a tail figure.
        # A share that collapses once the top symbols are removed is a
        # property of those symbols, not of the gate.
        print()
        print("  CONCENTRATION of the >=2% set:")
        big = [(m, sym) for m, sym in signed_by_sym if abs(m) >= 2.0]
        bysym: dict[str, int] = {}
        for _m, sym in big:
            bysym[sym] = bysym.get(sym, 0) + 1
        top = sorted(bysym.items(), key=lambda kv: -kv[1])[:5]
        print(f"    {len(big)} events across {len(bysym)} symbols")
        for sym, n in top:
            print(f"      {sym:<16} {n:4d} ({100.0*n/max(1,len(big)):4.1f}%)")
        top5 = sum(n for _s, n in top)
        print(f"    top-5 symbols = {top5} of {len(big)} "
              f"({100.0*top5/max(1,len(big)):.1f}%)")
        excl = {s for s, _ in top}
        rest = [m for m, sym in signed_by_sym if sym not in excl]
        if rest:
            ra = [abs(m) for m in rest]
            print(f"    EXCLUDING those 5 symbols: n={len(rest)}, "
                  f"|move| median={_pct(ra,0.5):.2f}, "
                  f">=2%: {sum(1 for v in ra if v>=2.0)} "
                  f"({100.0*sum(1 for v in ra if v>=2.0)/len(rest):.1f}%), "
                  f">=4%: {sum(1 for v in ra if v>=4.0)} "
                  f"({100.0*sum(1 for v in ra if v>=4.0)/len(rest):.1f}%)")

    print()
    print("-" * 74)
    print("(b) GAP IN BARS  (1h lane, so bars == hours)")
    print("-" * 74)
    if gaps_h:
        for label, n in _hist(gaps_h, (1.0, 2.0, 4.0, 8.0, 11.0, 12.0)):
            bar = "#" * min(60, int(60.0 * n / max(1, n_paired)))
            print(f"    {label:>9} h : {n:5d} ({100.0*n/n_paired:5.1f}%) {bar}")
        long_tail = sum(1 for g in gaps_h if g >= 8.0)
        print(f"  right tail >=8h: {long_tail} "
              f"({100.0*long_tail/n_paired:.1f}%) -- a long tail means the "
              f"(symbol, direction) key is too coarse")

    print()
    print("-" * 74)
    print(f"(c) FIRST CROSSING AFTER A QUIET PERIOD (>= {QUIET_HOURS}h of no "
          f"decision for that symbol+direction before the suppressor)")
    print("-" * 74)
    print(f"  new-episode suppressions : {new_episode} of {len(rows)} "
          f"({100.0*new_episode/len(rows):.1f}%)")
    for c in MOVE_CUTS:
        print(f"    ... and price moved >= {c:>4.1f}% : "
              f"{new_episode_moved[c]}")

    print()
    print("-" * 74)
    print("WORST 15 BY PRICE MOVE -- the concrete cases")
    print("-" * 74)
    print(f"  {'move%':>7} {'gap_h':>6}  {'symbol':<14} {'dir':<6} when")
    for mv, gp, sym, d, when in sorted(worst, reverse=True)[:15]:
        print(f"  {mv:7.2f} {gp:6.2f}  {sym:<14} {d:<6} {when}")

    print()
    print("=" * 74)
    print(f"POPULATION: {len(rows)} suppressed 1h decisions, "
          f"{len(symbols)} symbols, {WINDOW_DAYS}d to "
          f"{now.date().isoformat()}; {len(moves_abs)} priced")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
