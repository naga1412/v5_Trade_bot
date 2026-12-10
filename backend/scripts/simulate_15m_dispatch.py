#!/usr/bin/env python3
"""READ-ONLY: simulate score -> gates -> dedup on historical 15m shadow data.

STEP 3 of the 15m-lane work order. Not raw crossing counts: the full
dispatch pipeline is replayed over the candidate stream at each
threshold, and dispatches/day is what comes out.

THE CANDIDATE STREAM IS `shadow_trades`, AND THAT IS A CONSTRAINT, NOT A
CHOICE. `predictions` holds 184,056 rows and every one is 1h -- zero 15m
rows (verified 2026-11-14). `shadow_observations` is per-entry, not
per-candle. So the only 15m score history that exists is the entry_score
of shadow trades, i.e. crossings that already cleared the shadow bar of
0.30. Two consequences, both stated on the page:

  1. Thresholds BELOW 0.30 cannot be simulated. The grid starts at 0.30.
  2. The shadow worker holds one open position per (symbol, timeframe)
     (`shadow/worker.py:1259`), so a re-crossing during an open hold is
     NOT a shadow trade and is absent from the stream. The simulated
     candidate count is therefore a LOWER bound on raw crossings. The
     direction of that bias matters for a flood target: under-counting
     candidates under-estimates volume.

THE CALIBRATION IS WHAT MAKES THE 15m NUMBER WORTH ANYTHING. The same
simulator is run on 1h shadow data and compared to the OBSERVED 1h
dispatch stream in `dispatch_decisions`, re-queried for the SAME 30-day
window. If the simulator cannot reproduce the lane with a known answer,
its output on the lane without one is a guess with decimals.

IT IS A BRACKET TEST, NOT AN EQUALITY TEST, because production's 1h gate
applies the L2 boost (+0.10 agree / -0.15 oppose; 19,056 of 29,375
decisions in 30d carried one, read from the running object's own decision
strings) and shadow_trades has no layer2 columns to replay it from. So
the claim tested is: observed 1h sends fall INSIDE [sim with every row
penalised, sim with every row boosted]. The pure-score ratio sim/observed
is printed for scale. The gap measures, net, the stream thinning above,
the universe difference (shadow vs live fleet), and the gates not
replayed -- instead of leaving each as a separate caveat.

GATES REPLAYED, with the values the running object actually applied
(read back from its own decision strings, 2026-11-14):

  * score bar: |entry_score| >= T, BOTH directions
    (MIN_ENTRY_SCORE_LONG = MIN_ENTRY_SCORE_SHORT = 0.36 today,
    DISABLE_SHORT_SIGNALS = False)
  * mtf low agreement: block when mtf_agreement is not NULL and < 3
    (MTF_MIN_AGREEMENT_1H = 3; NULL passes -- fail-open, by contract)
  * mtf higher-tf veto: block LONG when 1d < 0 and 1w < 0, SHORT when
    both > 0 (MTF_HIGHER_TF_VETO on, 212 blocks observed in 30d)
  * regime (POST-HOC, calibration B only): read from production's own logged
    verdicts. Absent until 2026-12-10, when it was found that the gate had
    blocked nearly every LONG since 2026-11-25 and B had not modelled it
  * dedup: 12h per (symbol, direction) on SIMULATED sends, in time order
    (TELEGRAM_DEDUP_COOLDOWN_HOURS = 12.0). HELD AT 12h DELIBERATELY:
    it is mismatched at 15m (median hold 2.07h, so 12h is ~5.8 holding
    periods vs ~1.8 on 1h, ~3.2x more restrictive) but it over-suppresses,
    which errs toward FEWER cards -- the safe direction for a human
    verifier. Measured, not changed.

GATES NOT REPLAYED, each with its observed rate so the omission is sized:
funding block (2 of ~31k decisions in 30d), live cooldown (0 fires in 30d
-- enabled, but keyed on live-trade close, which telegram-approve rarely
produces), per-symbol open-position and max-positions (0 rows in 30d).

THE L2 BOOST IS BRACKETED, NOT SIMULATED. The gate adds +0.10 when L2
agrees and -0.15 when it opposes (PATTERN_BOOST_ENABLED on, 19,056 of
29,375 decisions in 30d), but `shadow_trades` carries no layer2_*
columns, so it cannot be replayed row by row. And on 15m L2 is the
outcome-fitted object (step 2), so even an exact replay would be a
replay of the contamination. So for each T the PRIMARY figure is the
pure score bar, and the bracket [T-0.10, T+0.15] bounds every possible
L2 outcome: the low edge is "every row boosted", the high edge is
"every row penalised".

Writes nothing. Exits 0 whether or not the target is hit.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

THRESHOLDS = (0.30, 0.33, 0.36, 0.40, 0.44)
BOOST, PENALTY = 0.10, 0.15
DEDUP_HOURS = 12.0
MTF_MIN_AGREEMENT = 3
WINDOWS_DAYS = (30, 90)
TARGET_PER_DAY = 25.0
# THE OBSERVED 1h STREAM IS RE-QUERIED FOR THE SAME WINDOW, every run.
# It was first hardcoded (1,018 sent, as-of 2026-11-14) on the theory that
# a re-queried answer would let a simulator that echoed the table pass.
# That theory was wrong: the simulator reads shadow_trades and the
# observation reads dispatch_decisions, so independence comes from the
# SOURCE TABLE, not from freezing a number. Freezing it only guaranteed
# that, three weeks later, the simulator's 30-day window and the
# observation's 30-day window were 22 days apart -- calibrating against a
# different period, which is the mismatch this section exists to catch.
# The 2026-11-14 values are kept only as a printed reference.
REFERENCE_1H_30D_2026_11_14 = {"sent": 1018, "reaching_dedup": 2605}


def _veto(direction: str, dirs: object) -> bool:
    """MTF_HIGHER_TF_VETO, exactly as dispatcher._apply_mtf_gate reads it."""
    if not isinstance(dirs, dict):
        return False
    d1d = dirs.get("1d", 0) or 0
    d1w = dirs.get("1w", 0) or 0
    if direction == "LONG":
        return d1d < 0 and d1w < 0
    if direction == "SHORT":
        return d1d > 0 and d1w > 0
    return False


def simulate(rows: list[dict], threshold: float, *, dedup_hours: float = DEDUP_HOURS) -> dict:
    """Replay the chain in time order. Pure, so it is testable.

    `rows` must be sorted by opened_at ascending. Each row needs: symbol,
    direction, score (abs entry_score), opened_at (aware datetime),
    mtf_agreement (int|None), dirs (dict|None).
    """
    from datetime import timedelta

    cooldown = timedelta(hours=dedup_hours)
    last_sent: dict[tuple[str, str], object] = {}
    n_cand = n_mtf_low = n_veto = n_reach = n_sent = n_supp = 0
    sent_syms: set[str] = set()
    for r in rows:
        if r["score"] < threshold:
            continue
        n_cand += 1
        if r["mtf_agreement"] is not None and r["mtf_agreement"] < MTF_MIN_AGREEMENT:
            n_mtf_low += 1
            continue
        if _veto(r["direction"], r["dirs"]):
            n_veto += 1
            continue
        n_reach += 1
        key = (r["symbol"], r["direction"])
        prev = last_sent.get(key)
        if prev is not None and (r["opened_at"] - prev) < cooldown:
            n_supp += 1
            continue
        last_sent[key] = r["opened_at"]
        n_sent += 1
        sent_syms.add(r["symbol"])
    return {
        "threshold": threshold, "candidates": n_cand, "mtf_low": n_mtf_low,
        "veto": n_veto, "reaching_dedup": n_reach, "suppressed": n_supp,
        "sent": n_sent, "sent_symbols": len(sent_syms),
    }


def _fmt(res: dict, days: int) -> str:
    supp_rate = (100.0 * res["suppressed"] / res["reaching_dedup"]) if res["reaching_dedup"] else 0.0
    return (
        f"  T>={res['threshold']:.2f}  cand {res['candidates']:5d} ({res['candidates']/days:6.2f}/d)"
        f"  mtf_low {res['mtf_low']:4d}  veto {res['veto']:4d}"
        f"  reach {res['reaching_dedup']:5d} ({res['reaching_dedup']/days:6.2f}/d)"
        f"  SENT {res['sent']:5d} = {res['sent']/days:6.2f}/d"
        f"  dedup-supp {supp_rate:5.1f}%  syms {res['sent_symbols']:3d}"
    )


# PRE-REGISTERED 2026-12-06, before the per-bar replay was first run, and
# not to be moved after it: the per-bar replay REPRODUCES the 1h lane if
# its SENT count and its reaching_dedup count are EACH within +/-10% of
# what dispatch_decisions observed over the same 30 days. Inside that, the
# replay logic is validated and the shadow calibration's 4.5x gap is the
# INPUT stream. Outside it, the replay itself is wrong and nothing this
# script prints about 15m means anything.
PERBAR_TOLERANCE = 0.10


def l2_effective_magnitude(
    direction: str, final_score: float, l2_dir: object, l2_conf: object,
    *, enabled: bool, min_conf: float, boost: float, penalty: float,
) -> float:
    """The magnitude the entry_quality gate compares to the bar, L2 applied.

    Uses production's OWN agree/oppose predicates, so what counts as
    agreement (direction match, confidence >= min, NEUTRAL never opposing,
    None never counting) cannot drift from the gate. The arithmetic mirrors
    _check_min_score: LONG compares entry_score, SHORT compares
    -entry_score, a boost is min(1, m + boost), a penalty max(-1, m - penalty).
    A test pins pass/fail equivalence against _check_min_score itself.
    """
    from types import SimpleNamespace

    from app.core.gates.entry_quality import (
        _layer2_agrees_with_signal,
        _layer2_opposes_signal,
    )

    mag = float(final_score) if direction == "LONG" else -float(final_score)
    if not enabled:
        return mag
    sig = SimpleNamespace(layer2_direction=l2_dir, layer2_confidence=l2_conf)
    if _layer2_agrees_with_signal(direction, sig, min_conf):
        return min(1.0, mag + boost)
    if _layer2_opposes_signal(direction, sig, min_conf):
        return max(-1.0, mag - penalty)
    return mag


async def main() -> int:
    import datetime as dt

    import sqlalchemy as sa

    from app.db.session import get_session_factory

    now = dt.datetime.now(dt.timezone.utc)
    print("=" * 96)
    print("15m DISPATCH SIMULATION -- score -> mtf gates -> 12h dedup, read-only")
    print("=" * 96)
    print(f"as-of (UTC): {now.isoformat(timespec='seconds')}")
    print(f"gate values (read back from running decisions): MIN_ENTRY bar swept, "
          f"MTF_MIN_AGREEMENT={MTF_MIN_AGREEMENT}, veto on, dedup={DEDUP_HOURS}h, "
          f"both directions")
    print(f"L2 boost bracketed, not replayed: [T-{BOOST}, T+{PENALTY}]")
    print(f"target: ~{TARGET_PER_DAY:.0f} sent/day (deliberately below the observed 1h rate,"
          " printed in the calibration section)")
    print()

    session_factory = get_session_factory()

    async def load(tf: str, days: int) -> tuple[list[dict], dict]:
        async with session_factory() as s:
            raw = (await s.execute(sa.text(
                "SELECT symbol, direction, entry_score, opened_at, mtf_agreement, "
                "       mtf_directions_json, symbol_source "
                "FROM shadow_trades "
                "WHERE timeframe = :tf AND opened_at > now() - make_interval(days => :d) "
                "ORDER BY opened_at"
            ), {"tf": tf, "d": days})).all()
        rows: list[dict] = []
        excl = {"null_score": 0, "bad_dir": 0, "bad_json": 0}
        for r in raw:
            if r.entry_score is None:
                excl["null_score"] += 1
                continue
            if r.direction not in ("LONG", "SHORT"):
                excl["bad_dir"] += 1
                continue
            dirs = r.mtf_directions_json
            if isinstance(dirs, str):
                try:
                    dirs = json.loads(dirs)
                except ValueError:
                    excl["bad_json"] += 1
                    dirs = None
            oa = r.opened_at
            if oa.tzinfo is None:
                oa = oa.replace(tzinfo=dt.timezone.utc)
            rows.append({
                "symbol": r.symbol, "direction": r.direction,
                "score": abs(float(r.entry_score)), "opened_at": oa,
                "mtf_agreement": r.mtf_agreement, "dirs": dirs,
                "cohort": r.symbol_source,
            })
        return rows, excl

    # ---- CALIBRATION FIRST: the lane with a known answer -------------------
    print("-" * 96)
    print("CALIBRATION -- same simulator on 1h shadow, 30d, vs the OBSERVED 1h dispatch stream")
    print("-" * 96)
    rows1h, excl1h = await load("1h", 30)
    syms1h = len({r["symbol"] for r in rows1h})
    print(f"  1h shadow rows: {len(rows1h)}  symbols: {syms1h}  "
          f"excluded: {excl1h}")
    async with session_factory() as s:
        obs = (await s.execute(sa.text(
            "SELECT "
            "  count(*) FILTER (WHERE outcome = 'sent_telegram') AS sent, "
            "  count(*) FILTER (WHERE outcome IN "
            "    ('sent_telegram', 'suppressed_telegram_dedup')) AS reach, "
            "  count(DISTINCT symbol) FILTER "
            "    (WHERE outcome = 'sent_telegram') AS syms "
            "FROM dispatch_decisions "
            "WHERE timeframe = '1h' AND created_at > now() - interval '30 days'"
        ))).one()
    o = {"sent": int(obs.sent), "reaching_dedup": int(obs.reach),
         "sent_symbols": int(obs.syms)}

    # Today's bar on 1h is 0.36 both directions (read back from the running
    # object). Pure score, then the L2 bracket around it.
    cal = simulate(rows1h, 0.36)
    cal_boosted = simulate(rows1h, max(0.30, 0.36 - BOOST))
    cal_penal = simulate(rows1h, 0.36 + PENALTY)
    print("  pure score  " + _fmt(cal, 30).lstrip())
    print(f"  L2 bracket: sent/day [{cal_penal['sent']/30:.2f} all penalised"
          f"  ..  {cal_boosted['sent']/30:.2f} all boosted"
          f"{' (low edge clamped at the 0.30 data floor)' if 0.36 - BOOST < 0.30 else ''}]")
    print(f"  OBSERVED 1h, same 30d window: reaching_dedup {o['reaching_dedup']} "
          f"({o['reaching_dedup']/30:.2f}/d)  SENT {o['sent']} = {o['sent']/30:.2f}/d  "
          f"dedup-supp {100.0*(o['reaching_dedup']-o['sent'])/max(1, o['reaching_dedup']):.1f}%  "
          f"syms {o['sent_symbols']}")
    ref = REFERENCE_1H_30D_2026_11_14
    print(f"  (reference, 2026-11-14 window: sent {ref['sent']}, "
          f"reaching_dedup {ref['reaching_dedup']} -- printed, not compared)")
    inside = cal_penal["sent"] <= o["sent"] <= cal_boosted["sent"]
    ratio = cal["sent"] / o["sent"] if o["sent"] else float("nan")
    print(f"  CALIBRATION: observed {'INSIDE' if inside else 'OUTSIDE'} the "
          f"simulated L2 bracket.  pure-score sim/observed = {ratio:.3f}")
    if not inside:
        print("  !! OUTSIDE THE BRACKET -- the simulator does not reproduce the "
              "known lane. Read the 15m sweep below as unvalidated.")
    print(f"  shadow 1h universe {syms1h} symbols vs {o['sent_symbols']} live "
          f"sent-symbols -- part of any gap is universe, not thinning")
    print()

    # ---- CALIBRATION B: the per-bar 1h stream, L2 replayed EXACTLY ---------
    # predictions is the stream production actually evaluates: one row per
    # (symbol, 1h bar) for the live fleet plus the BTC singleton, the same
    # population dispatch_decisions records. layer_scores['2'] carries L2's
    # direction and confidence, so the boost is REPLAYED, not bracketed.
    # This is the equality test the shadow calibration could not be.
    from app.config import get_settings

    st = get_settings()
    l2cfg = {
        "enabled": bool(st.PATTERN_BOOST_ENABLED),
        "min_conf": float(st.PATTERN_BOOST_MIN_CONFIDENCE),
        "boost": float(st.PATTERN_BOOST_AMOUNT),
        "penalty": float(st.PATTERN_PENALTY_AMOUNT),
    }
    bar_long, bar_short = st.MIN_ENTRY_SCORE_LONG, st.MIN_ENTRY_SCORE_SHORT
    print("-" * 96)
    print("CALIBRATION B -- per-bar 1h predictions, L2 replayed exactly, vs OBSERVED")
    print("-" * 96)
    print(f"  container settings: MIN_ENTRY_SCORE_LONG={bar_long} "
          f"MIN_ENTRY_SCORE_SHORT={bar_short} DISABLE_SHORT_SIGNALS="
          f"{st.DISABLE_SHORT_SIGNALS} L2={l2cfg} "
          f"MTF_MIN_AGREEMENT_1H={st.MTF_MIN_AGREEMENT_1H} "
          f"MTF_HIGHER_TF_VETO={st.MTF_HIGHER_TF_VETO} "
          f"TELEGRAM_DEDUP_COOLDOWN_HOURS={st.TELEGRAM_DEDUP_COOLDOWN_HOURS}")
    mismatch = []
    if bar_long != bar_short:
        mismatch.append("LONG and SHORT bars differ; the replay applies ONE bar")
    if int(st.MTF_MIN_AGREEMENT_1H) != MTF_MIN_AGREEMENT:
        mismatch.append(f"MTF_MIN_AGREEMENT_1H != replayed {MTF_MIN_AGREEMENT}")
    if not st.MTF_HIGHER_TF_VETO:
        mismatch.append("veto OFF in the container but replayed ON")
    if float(st.TELEGRAM_DEDUP_COOLDOWN_HOURS or 0) != DEDUP_HOURS:
        mismatch.append(f"dedup != replayed {DEDUP_HOURS}h")
    if st.DISABLE_SHORT_SIGNALS:
        mismatch.append("shorts disabled in the container but replayed")
    for m in mismatch:
        print(f"  !! REPLAY/CONTAINER MISMATCH: {m}")
    async with session_factory() as s:
        praw = (await s.execute(sa.text(
            "SELECT symbol, ts, final_score, direction, mtf_agreement, "
            "       mtf_directions_json, layer_scores -> '2' AS l2 "
            "FROM predictions "
            "WHERE timeframe = '1h' AND ts > now() - interval '30 days' "
            "ORDER BY ts, id"
        ))).all()
        n_decisions = (await s.execute(sa.text(
            "SELECT count(*) FROM dispatch_decisions "
            "WHERE timeframe = '1h' AND created_at > now() - interval '30 days'"
        ))).scalar_one()
        # THE REGIME GATE (added 2026-12-10). B never modelled it, and the
        # mismatch checklist above never named it. It turned bear on
        # 2026-11-25 and has blocked nearly every LONG since. Production
        # logs the verdict per (symbol, bar), so it is READ, not modelled.
        decided = (await s.execute(sa.text(
            "SELECT symbol, ts, gate_verdicts @> CAST(:rb AS jsonb) AS regime_block "
            "FROM dispatch_decisions WHERE timeframe = '1h' "
            "AND ts > now() - interval '30 days'"
        ), {"rb": '[{"gate": "regime", "verdict": "block"}]'})).all()
    pexcl = {"null_score": 0, "neutral": 0, "bad_json": 0}
    pure_rows: list[dict] = []
    l2_rows: list[dict] = []
    seen_keys: set[tuple[str, object]] = set()
    dup_keys = 0
    for r in praw:
        if r.final_score is None:
            pexcl["null_score"] += 1
            continue
        if r.direction not in ("LONG", "SHORT"):
            # aggregator NEUTRAL band: no proposal, no decision row
            pexcl["neutral"] += 1
            continue
        dirs = r.mtf_directions_json
        if isinstance(dirs, str):
            try:
                dirs = json.loads(dirs)
            except ValueError:
                pexcl["bad_json"] += 1
                dirs = None
        l2 = r.l2
        if isinstance(l2, str):
            l2 = json.loads(l2)
        l2_dir = l2.get("direction") if isinstance(l2, dict) else None
        l2_conf = l2.get("confidence") if isinstance(l2, dict) else None
        ts = r.ts if r.ts.tzinfo is not None else r.ts.replace(tzinfo=dt.timezone.utc)
        if (r.symbol, ts) in seen_keys:
            dup_keys += 1
        seen_keys.add((r.symbol, ts))
        base = {"symbol": r.symbol, "direction": r.direction, "opened_at": ts,
                "mtf_agreement": r.mtf_agreement, "dirs": dirs}
        pure_rows.append({**base, "score": abs(float(r.final_score))})
        l2_rows.append({**base, "score": l2_effective_magnitude(
            r.direction, float(r.final_score), l2_dir, l2_conf, **l2cfg)})
    n_dir = len(l2_rows)
    print(f"  predictions 1h, 30d: {len(praw)} rows, {n_dir} directional "
          f"({n_dir/30:.1f}/d) over {len({r['symbol'] for r in l2_rows})} symbols; "
          f"excluded {pexcl}; duplicate (symbol, ts): {dup_keys}")
    print(f"  dispatch_decisions 1h, same window: {n_decisions} rows "
          f"({n_decisions/30:.1f}/d) -- every directional prediction should be one")
    cal_bar = float(bar_long) if bar_long is not None else 0.36
    pb = simulate(l2_rows, cal_bar)
    print("  per-bar, L2 exact  " + _fmt(pb, 30).lstrip())
    print(f"  OBSERVED           reach {o['reaching_dedup']:5d} ({o['reaching_dedup']/30:6.2f}/d)"
          f"  SENT {o['sent']:5d} = {o['sent']/30:6.2f}/d"
          f"  dedup-supp {100.0*(o['reaching_dedup']-o['sent'])/max(1, o['reaching_dedup']):5.1f}%"
          f"  syms {o['sent_symbols']:3d}")
    r_sent = pb["sent"] / o["sent"] if o["sent"] else float("nan")
    r_reach = pb["reaching_dedup"] / o["reaching_dedup"] if o["reaching_dedup"] else float("nan")
    ok = (abs(r_sent - 1.0) <= PERBAR_TOLERANCE and abs(r_reach - 1.0) <= PERBAR_TOLERANCE)
    print(f"  PRE-REGISTERED (+/-{PERBAR_TOLERANCE:.0%} on SENT and on reach): "
          f"sim/obs SENT {r_sent:.3f}, reach {r_reach:.3f} -> "
          f"{'REPRODUCES the 1h lane' if ok else 'DOES NOT REPRODUCE the 1h lane'}")
    # The same replay with the regime gate applied, then also without the bars
    # that never became a decision (the silent returns ahead of the gates).
    # POST-HOC: found after B failed. Same tolerance, not re-chosen.
    def _utc(t: dt.datetime) -> dt.datetime:
        return t if t.tzinfo is not None else t.replace(tzinfo=dt.timezone.utc)

    blocked = {(r.symbol, _utc(r.ts)) for r in decided if r.regime_block}
    known_keys = {(r.symbol, _utc(r.ts)) for r in decided}
    for label, keep in (
        ("+ regime gate", lambda k: k not in blocked),
        ("+ regime gate, decided bars only", lambda k: k in known_keys and k not in blocked),
    ):
        kept = [r for r in l2_rows if keep((r["symbol"], r["opened_at"]))]
        pr = simulate(kept, cal_bar)
        rs = pr["sent"] / o["sent"] if o["sent"] else float("nan")
        rr = pr["reaching_dedup"] / o["reaching_dedup"] if o["reaching_dedup"] else float("nan")
        good = abs(rs - 1.0) <= PERBAR_TOLERANCE and abs(rr - 1.0) <= PERBAR_TOLERANCE
        print(f"  POST-HOC B {label}: SENT {pr['sent'] / 30:.2f}/d, sim/obs SENT {rs:.3f}, "
              f"reach {rr:.3f} -> {'inside' if good else 'OUTSIDE'} +/-{PERBAR_TOLERANCE:.0%}")
    print(f"  regime gate: {len(blocked)} of {len(known_keys)} logged decisions blocked by it")
    print()
    print("  THRESHOLD SHAPE -- sent/day at each T, and as a fraction of T=0.36:")
    shapes = {
        "per-bar 1h, L2 exact": l2_rows,
        "per-bar 1h, pure score": pure_rows,
        "shadow 1h, pure score": rows1h,
    }
    for name, rs in shapes.items():
        at = {t: simulate(rs, t)["sent"] for t in THRESHOLDS}
        ref036 = at[0.36] or 1
        cells = "  ".join(f"{t:.2f}:{at[t]/30:6.2f} ({at[t]/ref036:4.2f})" for t in THRESHOLDS)
        print(f"  {name:24s} {cells}")
    print()

    # ---- THE 15m SWEEP ----------------------------------------------------
    for days in WINDOWS_DAYS:
        rows, excl = await load("15m", days)
        syms = len({r["symbol"] for r in rows})
        print("-" * 96)
        print(f"15m, last {days}d -- {len(rows)} shadow rows, {syms} symbols, excluded: {excl}")
        print("-" * 96)
        print("PRIMARY (pure score bar, no L2):")
        best = None
        for t in THRESHOLDS:
            res = simulate(rows, t)
            print(_fmt(res, days))
            per_day = res["sent"] / days
            if best is None or abs(per_day - TARGET_PER_DAY) < abs(best[1] - TARGET_PER_DAY):
                best = (t, per_day)
        at = {t: simulate(rows, t)["sent"] for t in THRESHOLDS}
        ref036 = at[0.36] or 1
        print("  shape vs T=0.36: " + "  ".join(
            f"{t:.2f}:{at[t]/ref036:4.2f}" for t in THRESHOLDS))
        print()
        print(f"L2 BRACKET at each T (sent/day): [all boosted = T-{BOOST} | all penalised = T+{PENALTY}]")
        for t in THRESHOLDS:
            lo = simulate(rows, max(0.30, t - BOOST))["sent"] / days
            hi = simulate(rows, t + PENALTY)["sent"] / days
            print(f"  T>={t:.2f}  [{lo:6.2f}  ..  {hi:6.2f}] sent/day"
                  + ("   (low edge clamped at the 0.30 floor of the data)" if t - BOOST < 0.30 else ""))
        print()
        if best is not None:
            print(f"  nearest to {TARGET_PER_DAY:.0f}/day on the PRIMARY: T>={best[0]:.2f} at {best[1]:.2f}/day")
        print()

    print("=" * 96)
    print("READ THIS WITH: candidates are a LOWER bound (one open shadow position per")
    print("symbol+tf hides re-crossings during a hold); the 1h SIM/OBS ratio above is that")
    print("bias measured. Dedup held at 12h -- over-suppresses at 15m, the safe direction.")
    print("=" * 96)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
