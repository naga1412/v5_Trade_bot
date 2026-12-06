#!/usr/bin/env python3
"""READ-ONLY: read the live lane back OFF THE RUNNING OBJECT, and evaluate
the pre-registered rollback triggers.

Steps 5 and 6 of the 15m-lane work order. The triggers this evaluates are
pre-registered in docs/superpowers/decisions/
2026-12-06-15m-lane-rollback-triggers-preregistration.md, committed before
the flip. This script is the instrument those triggers are read with, so a
trigger cannot quietly become "whatever the probe happened to print".

WHY "THE RUNNING OBJECT" AND NOT .env. config.py carries extra="ignore":
a misspelled variable name silently takes the default, so the .env file
proves nothing. And `docker compose restart` keeps the container's old
environment. So the lane is read back four independent ways, and the ones
that count are the workers' OWN reports of what they are running:

  [1] Settings in the container (fresh interpreter, the container's env)
  [2] the keepalive and futures_poll supervisors' heartbeats, whose details
      carry the timeframe each supervisor is actually running
  [3] what is actually being written to predictions -- including the BTC
      singleton, which has no supervisor heartbeat of its own (every
      run_live_prediction instance shares the live_worker heartbeat)
  [4] healer C3's own expected-pair computation, run in the container

THE FLIP TIME IS READ FROM THE DATA. The live lane wrote zero 15m
predictions before the flip (verified 2026-11-14 and 2026-12-06), so the
first 15m prediction marks it. No input is needed and none can be wrong.

Writes nothing. Exits 0 whether or not a trigger fires; the verdicts are
printed, not encoded in the exit code, because this is a report.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LANE = "15m"
LANE_SECONDS = 900
# --- pre-registered triggers (see the pre-registration doc) ----------------
VOLUME_TRIGGER_PER_DAY = 40
# Dedup keys on (symbol, direction) with NO timeframe, so 1h sends from the
# 12h before the flip suppress 15m sends for up to 12h after it. Window A
# (the first 24h) understates the steady rate; window B (hours 12-24,
# doubled) does not. Either crossing 40/day fires.
CARRYOVER_HOURS = 12
# The structural signature of a 15m lane: bar closes at :15/:30/:45 as well
# as :00. A 1h lane sends only on :00 closes. Uniform 15m firing puts ~75%
# of sends off :00; fewer than half means the cards are not coming from
# 15m bars.
MIN_OFF_HOUR_SHARE = 0.50
# Bar close -> decision row on 1h, 30d to 2026-11-14 (1,018 sends):
BASELINE_1H_MEDIAN_S, BASELINE_1H_P90_S = 23.78, 54.33
# The pipeline is not expected to slow at 15m (same per-bar work); above
# this the 4x bar rate is costing something and is investigated, not
# reverted.
LATENCY_INVESTIGATE_MEDIAN_S = 60.0
HEALER_TICK_SECONDS = 300


def percentile(values: list[float], q: float) -> float | None:
    """Linear interpolation between closest ranks -- Postgres
    percentile_cont's definition, so figures compare with the baseline's."""
    if not values:
        return None
    s = sorted(values)
    pos = q * (len(s) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def volume_trigger(send_times: list[datetime], flip_at: datetime, now: datetime) -> dict:
    """Trigger 1, both windows, from the 15m send timestamps.

    A = sends in [flip, flip+24h); fires when A > 40.
    B = sends in [flip+12h, flip+24h), doubled; fires when 2*B > 40.
    Both fire the moment they are crossed -- neither waits for the 24h to
    finish, because a manual verifier is flooded in real time.
    """
    end = flip_at + timedelta(hours=24)
    b_start = flip_at + timedelta(hours=CARRYOVER_HOURS)
    a = sum(1 for t in send_times if flip_at <= t < end)
    b = sum(1 for t in send_times if b_start <= t < end)
    return {
        "elapsed_h": (now - flip_at).total_seconds() / 3600.0,
        "window_a": a,
        "window_b": b,
        "window_b_per_day": 2 * b,
        "fired_a": a > VOLUME_TRIGGER_PER_DAY,
        "fired_b": 2 * b > VOLUME_TRIGGER_PER_DAY,
        "complete": now >= end,
    }


def off_hour_share(bar_closes: list[datetime]) -> float | None:
    """Fraction of bar closes that are NOT on the hour."""
    if not bar_closes:
        return None
    return sum(1 for t in bar_closes if t.minute != 0) / len(bar_closes)


def _age(now: datetime, t: datetime | None) -> str:
    return "never" if t is None else f"{(now - t).total_seconds():.0f}s ago"


async def main() -> int:
    import datetime as dt

    import sqlalchemy as sa

    from app.config import get_settings
    from app.db.session import get_session_factory

    now = dt.datetime.now(dt.timezone.utc)
    verdicts: list[str] = []
    print("=" * 92)
    print(f"LIVE LANE READ-BACK -- read-only. as-of {now.isoformat(timespec='seconds')}")
    print("=" * 92)

    # [1] settings ---------------------------------------------------------
    st = get_settings()
    lane_setting = getattr(st, "LIVE_LANE_TIMEFRAME", "NOT_IN_SCHEMA (pre-step-4 code)")
    print("[1] SETTINGS, container env (a fresh interpreter -- NOT yet the running object)")
    print(f"    LIVE_LANE_TIMEFRAME           = {lane_setting}")
    print(f"    MIN_ENTRY_SCORE_LONG / SHORT  = {st.MIN_ENTRY_SCORE_LONG} / "
          f"{getattr(st, 'MIN_ENTRY_SCORE_SHORT', 'NOT_IN_SCHEMA')}")
    print(f"    TELEGRAM_DEDUP_COOLDOWN_HOURS = {st.TELEGRAM_DEDUP_COOLDOWN_HOURS}")

    sf = get_session_factory()
    async with sf() as s:
        # [2] supervisors' own reports -----------------------------------
        print()
        print("[2] RUNNING OBJECT -- each supervisor's own heartbeat")
        hb = {r.worker_name: r for r in (await s.execute(sa.text(
            "SELECT worker_name, beat_at, last_status, details FROM worker_heartbeats "
            "WHERE worker_name IN ('ws_keepalive_task', 'futures_poll_task', "
            "'healer_detector_task')"
        ))).all()}
        sup_tfs: dict[str, object] = {}
        for name in ("ws_keepalive_task", "futures_poll_task", "healer_detector_task"):
            r = hb.get(name)
            if r is None:
                print(f"    {name:22s} NO HEARTBEAT ROW")
                continue
            d = r.details if isinstance(r.details, dict) else {}
            tf = d.get("timeframe")
            if name != "healer_detector_task":
                sup_tfs[name] = tf
            extra = (f"children={d.get('children')}"
                     + (f" producing={d.get('children_producing')}" if "children_producing" in d else ""))
            print(f"    {name:22s} beat {_age(now, r.beat_at):>12s}  status={r.last_status:6s}"
                  f"  timeframe={tf}  {extra if name != 'healer_detector_task' else ''}")

        # [3] what is being written --------------------------------------
        print()
        print("[3] RUNNING OBJECT -- what is actually being written to predictions")
        recent = (await s.execute(sa.text(
            "SELECT timeframe, count(*) AS n, count(DISTINCT symbol) AS syms, max(ts) AS last_ts "
            "FROM predictions WHERE ts > now() - interval '2 hours' GROUP BY timeframe ORDER BY timeframe"
        ))).all()
        for r in recent:
            print(f"    last 2h  tf={r.timeframe:4s} rows={r.n:6d} symbols={r.syms:4d} newest bar open {r.last_ts}")
        if not recent:
            print("    last 2h  NO predictions rows at all")
        btc = (await s.execute(sa.text(
            "SELECT timeframe, ts FROM predictions WHERE symbol = 'BTC/USDT' "
            "ORDER BY ts DESC, id DESC LIMIT 1"
        ))).one_or_none()
        print(f"    BTC/USDT singleton newest row: "
              f"{'none' if btc is None else f'tf={btc.timeframe} bar open {btc.ts}'}")
        flip_at = (await s.execute(sa.text(
            "SELECT min(ts) FROM predictions WHERE timeframe = :tf"
        ), {"tf": LANE})).scalar_one()
        if flip_at is None:
            print(f"    FLIP: no {LANE} predictions rows exist -- the live lane has NOT flipped.")
        else:
            stale_1h = (await s.execute(sa.text(
                "SELECT count(*), count(DISTINCT symbol) FROM predictions "
                "WHERE timeframe = '1h' AND ts > :t"
            ), {"t": flip_at + timedelta(hours=1)})).one()
            print(f"    FLIP: first {LANE} bar open {flip_at} "
                  f"({(now - flip_at).total_seconds() / 3600:.1f}h ago)")
            print(f"    1h rows written more than 1h after the flip: {stale_1h[0]} rows, "
                  f"{stale_1h[1]} symbols (must be 0 -- anything else is a worker left on 1h)")

        # [4] healer C3 capacity ------------------------------------------
        print()
        print("[4] HEALER C3 -- its OWN expected-pair computation, run in this container")
        from app.healer import detectors

        c3_tf = None
        c3_match: bool | None = None
        expected: set[tuple[str, str]] = set()
        if not hasattr(detectors, "_c3_lane_timeframe"):
            print("    deployed healer PREDATES the C3 fix (no _c3_lane_timeframe) -- "
                  "capacity cannot be read from it")
        else:
            c3_tf = detectors._c3_lane_timeframe()
            expected = await detectors._load_expected_prediction_pairs(s)
            fleet = (await s.execute(sa.text(
                "SELECT cohort, count(DISTINCT symbol) FROM live_fleet_universe "
                "WHERE snapshot_at = (SELECT max(snapshot_at) FROM live_fleet_universe) "
                "GROUP BY cohort ORDER BY cohort"
            ))).all()
            fleet_syms = {r[0] for r in (await s.execute(sa.text(
                "SELECT DISTINCT symbol FROM live_fleet_universe "
                "WHERE snapshot_at = (SELECT max(snapshot_at) FROM live_fleet_universe)"
            ))).all()}
            from app.ws.keepalive import to_pair

            independent = {(to_pair(x), c3_tf) for x in fleet_syms} | {("BTC/USDT", c3_tf)}
            tfs = sorted({tf for _s, tf in expected})
            c3_match = independent == expected
            print(f"    C3 lane timeframe          = {c3_tf}")
            print(f"    fleet snapshot by cohort    = {[(r[0], r[1]) for r in fleet]}")
            print(f"    C3 expected pairs           = {len(expected)}  timeframes={tfs}")
            print(f"    independent count (fleet + BTC singleton, at C3's lane) = {len(independent)}"
                  f"  -> {'MATCH' if c3_match else 'MISMATCH'}")
            thr = LANE_SECONDS * 2 if c3_tf == LANE else 7200
            latest = {(r.symbol, r.timeframe): r.max_ts for r in (await s.execute(sa.text(
                "SELECT symbol, timeframe, max(ts) AS max_ts FROM predictions "
                "WHERE ts > now() - interval '2 days' GROUP BY symbol, timeframe"
            ))).all()}
            fresh = stale = never = 0
            for pair in expected:
                t = latest.get(pair)
                if t is None:
                    never += 1
                elif (now - t).total_seconds() > thr:
                    stale += 1
                else:
                    fresh += 1
            print(f"    of those: fresh {fresh}, stale {stale}, never-reported (2d) {never} "
                  f"(stale = newest bar open older than {thr}s)")
        c3_findings = (await s.execute(sa.text(
            "SELECT severity, count(*) FROM healer_findings "
            "WHERE detector_name = 'per_symbol_prediction_freshness' "
            "AND detected_at > now() - interval '24 hours' GROUP BY severity ORDER BY severity"
        ))).all()
        print(f"    C3 findings, last 24h: {[(r[0], r[1]) for r in c3_findings] or 'none'}")
        c3_crit_since_flip = 0
        if flip_at is not None:
            c3_crit_since_flip = (await s.execute(sa.text(
                "SELECT count(*) FROM healer_findings "
                "WHERE detector_name = 'per_symbol_prediction_freshness' "
                "AND severity = 'critical' AND detected_at >= :f"
            ), {"f": flip_at})).scalar_one()
            print(f"    C3 CRITICAL findings since the flip: {c3_crit_since_flip}")

        # [5] volume + [6] latency, only once the lane has flipped -------
        sends: list = []
        others: list = []
        if flip_at is not None:
            sends = (await s.execute(sa.text(
                "SELECT created_at, ts FROM dispatch_decisions "
                "WHERE timeframe = :tf AND outcome = 'sent_telegram' AND created_at >= :f "
                "ORDER BY created_at"
            ), {"tf": LANE, "f": flip_at})).all()
            others = (await s.execute(sa.text(
                "SELECT outcome, count(*) FROM dispatch_decisions "
                "WHERE timeframe = :tf AND created_at >= :f GROUP BY outcome ORDER BY 2 DESC"
            ), {"tf": LANE, "f": flip_at})).all()

    # ---- verdicts ---------------------------------------------------------
    print()
    if flip_at is not None:
        vt = volume_trigger([r.created_at for r in sends], flip_at, now)
        reach = sum(n for o, n in others if o in ("sent_telegram", "suppressed_telegram_dedup"))
        supp = sum(n for o, n in others if o == "suppressed_telegram_dedup")
        print(f"[5] VOLUME, {LANE} decisions since the flip ({vt['elapsed_h']:.1f}h elapsed"
              f"{'' if vt['complete'] else ', 24h NOT yet complete'})")
        print(f"    all outcomes: {[(o, n) for o, n in others]}")
        print(f"    window A [0h,24h) sent = {vt['window_a']}   "
              f"window B [12h,24h) sent = {vt['window_b']} -> {vt['window_b_per_day']}/day")
        print(f"    dedup suppression = {supp}/{reach} reaching dedup "
              f"= {100.0 * supp / reach if reach else 0.0:.1f}%")
        lat = [(r.created_at - (r.ts + timedelta(seconds=LANE_SECONDS))).total_seconds()
               for r in sends if r.ts is not None]
        n_null_ts = sum(1 for r in sends if r.ts is None)
        med, p90 = percentile(lat, 0.5), percentile(lat, 0.9)
        closes = [r.ts + timedelta(seconds=LANE_SECONDS) for r in sends if r.ts is not None]
        share = off_hour_share(closes)
        print()
        print(f"[6] LATENCY, bar close -> decision row, {LANE} sends: n={len(lat)} "
              f"(excluded {n_null_ts} with no bar ts)")
        print(f"    median {med if med is None else round(med, 2)}s  p90 "
              f"{p90 if p90 is None else round(p90, 2)}s   (1h baseline, same stage: "
              f"{BASELINE_1H_MEDIAN_S}s / {BASELINE_1H_P90_S}s)")
        print(f"    bar-wait: a {LANE} bar closes every 15 min, so a setup waits 7.5 min on "
              f"average (up to 15) instead of 30 (up to 60) -- up to 45 min earlier")
        print(f"    share of sends on :15/:30/:45 closes = "
              f"{'n/a' if share is None else f'{share:.0%}'} (15m signature; 1h lane = 0%)")
        if vt["fired_a"] or vt["fired_b"]:
            verdicts.append("TRIGGER 1 FIRED: volume > 40/day -> RECOMMEND REVERT")
        if med is not None and med > LATENCY_INVESTIGATE_MEDIAN_S:
            verdicts.append(f"latency median {med:.1f}s > {LATENCY_INVESTIGATE_MEDIAN_S:.0f}s -> investigate")
        if share is not None and len(closes) >= 8 and share < MIN_OFF_HOUR_SHARE:
            verdicts.append("TRIGGER 3: sends are not coming off 15m closes -> flip did not take")

    hb_heal = hb.get("healer_detector_task")
    if hb_heal is None or (now - hb_heal.beat_at).total_seconds() > 2 * HEALER_TICK_SECONDS \
            or hb_heal.last_status != "ok":
        verdicts.append("TRIGGER 2 FIRED: healer not reporting -> RECOMMEND IMMEDIATE REVERT")
    if flip_at is not None:
        if c3_tf != LANE or not expected or {tf for _s, tf in expected} != {LANE} or not c3_match:
            verdicts.append("TRIGGER 2 FIRED: C3 capacity not on the 15m lane -> RECOMMEND IMMEDIATE REVERT")
        if c3_crit_since_flip:
            verdicts.append("TRIGGER 2 FIRED: C3 CRITICAL since the flip (the lane is not producing) "
                            "-> RECOMMEND IMMEDIATE REVERT")
        lane_reads = {"setting": lane_setting, **sup_tfs,
                      "BTC singleton": None if btc is None else btc.timeframe}
        wrong = {k: v for k, v in lane_reads.items() if v != LANE}
        if wrong:
            verdicts.append(f"TRIGGER 3: lane read-back not 15m everywhere {wrong} -> flip did not take")
    print()
    print("=" * 92)
    print("VERDICTS: " + ("none fired" if not verdicts else ""))
    for v in verdicts:
        print(f"  !! {v}")
    print("=" * 92)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
