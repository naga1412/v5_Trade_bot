#!/usr/bin/env python3
"""READ-ONLY: read the live lane back OFF THE RUNNING OBJECT, PER SITE, and
evaluate the pre-registered rollback triggers.

Steps 5 and 6 of the 15m-lane work order. The triggers this evaluates are
pre-registered in docs/superpowers/decisions/
2026-12-06-15m-lane-rollback-triggers-preregistration.md, committed before
the flip. This script is the instrument those triggers are read with, so a
trigger cannot quietly become "whatever the probe happened to print".

WHY "THE RUNNING OBJECT" AND NOT .env. config.py carries extra="ignore":
a misspelled variable name silently takes the default, so the .env file
proves nothing. And `docker compose restart` keeps the container's old
environment. So the lane is read PER SITE, each from its own source, and
never aggregated before it is printed:

  [0] docker, on the host (passed in by the workflow): the lane keys in the
      host .env (DECLARED), in the container's env (as CREATED), and the
      container's start time. .env reaches the backend through compose
      `env_file:`, not a bind mount, so a changed .env needs `up -d` to
      reach the container; [0] shows whether it did.
  [1] Settings, in a fresh interpreter -- the container's env, NOT yet the
      running process
  [2] each supervisor's OWN heartbeat (keepalive, futures_poll), the
      healer's OWN C3 view (published in its heartbeat since 2026-12-06),
      and each supervisor's OWN start lines in the container log since
      the container started
  [3] what is actually being written to predictions -- the only read the
      BTC singleton has, since every run_live_prediction instance shares
      the live_worker heartbeat

THE LANE STATE IS READ FROM THE DATA. The live lane wrote zero 15m
predictions before the flip, so 15m bar-opens mark it. They are split into
RUNS at any gap over an hour, so a revert and a later re-flip read as two
runs, not one. No input is needed and none can be wrong.

Writes nothing. Exits 0 whether or not a trigger fires; the verdicts are
printed, not encoded in the exit code, because this is a report.

`--spawn-log` mode reads container log lines on stdin and prints a JSON
summary of each supervisor's start lines. The workflow runs it on the
runner and passes the result in; stdlib only, so it runs there.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sys
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LANE = "15m"
LANE_SECONDS = 900
BASE_LANE = "1h"
BASE_LANE_SECONDS = 3600
SINGLETON = "BTC/USDT"
# --- pre-registered triggers (see the pre-registration doc) ----------------
# Above this many cards a day, volume is worth a look. It is not a fault: a
# neutral market passes it on 41% of days with nothing wrong (issue #632), so
# what decides it is the same day's 1h share (operator, 2026-12-11), not this.
VOLUME_LOOK_PER_DAY = 40
# Dedup keys on (symbol, direction) with NO timeframe, so 1h sends from the
# 12h before the flip suppress 15m sends for up to 12h after it. Window A
# (the first 24h) understates the steady rate; window B (hours 12-24,
# doubled) does not.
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
# A gap of more than this between consecutive 15m bar-opens starts a new
# RUN: a container restart costs a bar or two, a revert and re-flip far
# more. Without runs, the first 15m row ever would date every later flip.
RUN_GAP_SECONDS = 3600
# Newest 15m bar-open older than this => the 15m lane is not writing.
STOPPED_AFTER_SECONDS = 3600
# After a container start the first 15m row is due within one bar plus
# slack -- the same allowance healer C3's boot grace uses at 15m (1200s).
FIRST_BAR_DUE_SECONDS = LANE_SECONDS + 300
# C3's close-to-write slack: a bar's row is due by close + this.
WRITE_SLACK_SECONDS = 120
# predictions has NO unique key on (symbol, timeframe, ts) -- only id and
# row_hash -- so two writers on one pair write two rows per bar, and a
# duplicate count CAN go red. Baseline, measured 2026-12-06:
BASELINE_DUP_GROUPS = "0 of 173,308 (symbol, 1h, ts) groups over 120 days"
# Amendment C. A pair this many due bars behind is SUSTAINED (45 min at
# 15m); fewer is a blip that the next close usually clears.
SUSTAINED_BARS = 3
# More than this share of the fleet behind is the LANE, not some symbols.
BROAD_SHARE = 0.10
# Last decision row per close, 1h, 14 days to 2026-12-10: 12,185 rows over
# 335 closes, 22 rows excluded (a joining futures_poll child's catch-up bar).
BASELINE_CLOSE_WORST_S, BASELINE_CLOSE_P99_S = 108.0, 83.7
SITES = ("ws_keepalive", "futures_poll")
# "ws_keepalive: starting ETH/USDT/15m (established_top20)" and
# "futures_poll: starting 1000PEPE/USDT/15m" -- one per child spawned.
CHILD_START = re.compile(
    r"\b(?P<site>ws_keepalive|futures_poll): starting "
    r"(?P<pair>[A-Z0-9]+/[A-Z0-9]+)/(?P<tf>\d+[mhdw])\b"
)
# "ws_keepalive: starting (tf=15m, refresh=3600s, hb=60s)" -- the
# supervisor's own line. Its absence means the log is incomplete, and an
# incomplete log proves nothing by what it does not contain.
SUPERVISOR_START = re.compile(
    r"\b(?P<site>ws_keepalive|futures_poll): starting \(tf=(?P<tf>\w+)"
)
# httpx's own line for a klines request, i.e. the interval ACTUALLY asked
# of the exchange: "... GET https://api.binance.com/api/v3/klines?
# symbol=ETHUSDT&interval=15m&limit=504 ...".
KLINE_FETCH = re.compile(
    r"GET https://(?P<host>f?api)\.binance\.com/\S*?klines\?"
    r"symbol=(?P<sym>[A-Z0-9]+)&interval=(?P<tf>\d+[mhdw])&limit=(?P<limit>\d+)"
)
# A worker seeds its history ONCE when it starts, with this limit. The
# shadow worker seeds its own symbols with the same limit on 1h AND 15m, so
# a spot count is live + shadow and is read against the shadow's symbols.
SEED_LIMIT = "504"
# futures_poll's per-minute poll. Nothing else on fapi uses limit=2.
POLL_LIMIT = "2"
# Live spot workers and the two shadow streams each hold ONE websocket here.
STREAM_PORT = 9443
SHADOW_STREAMS = 2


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
    """Whether the 15m volume needs the same-day 1h comparison.

    A = sends in [flip, flip+24h); B = sends in [flip+12h, flip+24h), doubled;
    C = sends in the last 24h, which goes on watching after the flip's own day.
    Any of them above VOLUME_LOOK_PER_DAY is a look, the moment it is crossed:
    a manual verifier is flooded in real time.
    """
    end = flip_at + timedelta(hours=24)
    b_start = flip_at + timedelta(hours=CARRYOVER_HOURS)
    a = sum(1 for t in send_times if flip_at <= t < end)
    b = sum(1 for t in send_times if b_start <= t < end)
    c = sum(1 for t in send_times if max(flip_at, now - timedelta(hours=24)) < t <= now)
    return {
        "elapsed_h": (now - flip_at).total_seconds() / 3600.0,
        "window_a": a,
        "window_b": b,
        "window_b_per_day": 2 * b,
        "last_24h": c,
        "look": max(a, 2 * b, c) > VOLUME_LOOK_PER_DAY,
        "complete": now >= end,
    }


def off_hour_share(bar_closes: list[datetime]) -> float | None:
    """Fraction of bar closes that are NOT on the hour."""
    if not bar_closes:
        return None
    return sum(1 for t in bar_closes if t.minute != 0) / len(bar_closes)


def spawn_log_summary(lines: Iterable[str]) -> dict[str, dict[str, object]]:
    """Each supervisor's own start lines: its lane, its children, the singleton.

    Runs on the workflow runner over `docker compose logs --since <container
    start>`, so it is stdlib only.
    """
    pairs: dict[str, set[tuple[str, str]]] = {s: set() for s in SITES}
    sup: dict[str, list[str]] = {s: [] for s in SITES}
    singleton: dict[str, int] = {s: 0 for s in SITES}
    for line in lines:
        m = SUPERVISOR_START.search(line)
        if m:
            sup[m["site"]].append(m["tf"])
            continue
        m = CHILD_START.search(line)
        if m:
            pairs[m["site"]].add((m["pair"], m["tf"]))
            if m["pair"] == SINGLETON:
                singleton[m["site"]] += 1
    return {
        s: {
            "supervisor_tfs": sup[s],
            "pairs": len(pairs[s]),
            "tfs": sorted({tf for _p, tf in pairs[s]}),
            "singleton_starts": singleton[s],
        }
        for s in SITES
    }


def fetch_log_summary(lines: Iterable[str]) -> dict[str, object]:
    """The bar intervals the workers really REQUESTED, from httpx's log.

    This is behaviour, not configuration: the interval is read out of the
    URL that left the process. Seeds are one per worker start; polls are
    futures_poll's.
    """
    seeds: dict[str, int] = {}
    seeded: dict[str, set[str]] = {}
    polls: dict[str, int] = {}
    polled: dict[str, set[str]] = {}
    singleton: dict[str, int] = {}
    for line in lines:
        m = KLINE_FETCH.search(line)
        if not m:
            continue
        market = "futures" if m["host"] == "fapi" else "spot"
        if m["limit"] == SEED_LIMIT:
            key = f"{market} {m['tf']}"
            seeds[key] = seeds.get(key, 0) + 1
            seeded.setdefault(key, set()).add(m["sym"])
            if m["sym"] == SINGLETON.replace("/", ""):
                singleton[key] = singleton.get(key, 0) + 1
        elif m["limit"] == POLL_LIMIT and market == "futures":
            polls[m["tf"]] = polls.get(m["tf"], 0) + 1
            polled.setdefault(m["tf"], set()).add(m["sym"])
    return {
        "seeds": seeds,
        "seed_symbols": {k: len(v) for k, v in seeded.items()},
        "singleton_seeds": singleton,
        "polls": polls,
        "poll_symbols": {k: len(v) for k, v in polled.items()},
    }


def established_to(proc_net_tcp: str, port: int) -> int:
    """ESTABLISHED sockets whose REMOTE port is `port`, from /proc/net/tcp.

    One live spot worker is one websocket, so this counts the worker tasks
    inside the process without asking the process: a second BTC task is a
    second socket even though dedup would hide everything it dispatches.
    """
    n = 0
    for line in proc_net_tcp.splitlines():
        f = line.split()
        # sl local_address rem_address st ...; state 01 = ESTABLISHED
        if len(f) > 3 and f[3] == "01" and ":" in f[2] and int(f[2].split(":")[1], 16) == port:
            n += 1
    return n


def worker_of(symbol: str, source: str) -> str:
    """Which spawn site writes this (symbol, cohort)'s predictions."""
    if symbol == SINGLETON:
        return "BTC singleton"
    return "futures_poll" if source == "futures_poll" else "keepalive"


def off_hour_writers(rows: Iterable[tuple[str, str, datetime]]) -> dict[str, set[str]]:
    """Which symbols each worker wrote OFF-hour bars for.

    `rows` is (symbol, symbol_source, bar open). The bar open is the
    exchange's own kline open time, so one at :15/:30/:45 cannot have come
    from a 1h subscription, whatever any setting says.
    """
    out: dict[str, set[str]] = {}
    for symbol, source, opened in rows:
        if opened.minute != 0:
            out.setdefault(worker_of(symbol, source), set()).add(symbol)
    return out


def spawn_attests(summary: dict | None, site: str) -> tuple[bool | None, str]:
    """Does `site`'s own log attest it did NOT start the singleton?

    True = its start line is present and the singleton is not among its
    children. False = it started the singleton. None = CANNOT ATTEST: no log
    was passed in, or the supervisor's own start line is missing, so the log
    is incomplete -- and an incomplete log's silence is not evidence.
    """
    if summary is None:
        return None, "spawn log not provided"
    s = summary.get(site)
    if not s or not s.get("supervisor_tfs"):
        return None, "supervisor start line absent -- log incomplete, cannot attest"
    if s.get("singleton_starts"):
        return False, f"STARTED {SINGLETON} {s['singleton_starts']}x"
    return True, f"{s['pairs']} pairs started, {SINGLETON} not among them"


def lane_runs(bar_opens: Iterable[datetime]) -> list[tuple[datetime, datetime]]:
    """Contiguous runs of 15m bar-opens; a gap over RUN_GAP_SECONDS splits."""
    runs: list[tuple[datetime, datetime]] = []
    for t in sorted(set(bar_opens)):
        if runs and (t - runs[-1][1]).total_seconds() <= RUN_GAP_SECONDS:
            runs[-1] = (runs[-1][0], t)
        else:
            runs.append((t, t))
    return runs


def lane_state(
    runs: list[tuple[datetime, datetime]],
    now: datetime,
    reads: dict[str, str | None],
    started_at: datetime | None,
) -> str:
    """NOT_FLIPPED, FLIP_PENDING, FLIPPED, STOPPED, REVERTED or MIXED.

    `reads` are the RUNNING OBJECT's own lane reports -- supervisor
    heartbeats, the healer's C3 view. None means that site did not report,
    and it is left out rather than guessed.

      FLIPPED       the latest 15m run is still writing
      FLIP_PENDING  every running read is 15m, no 15m bar yet, and the
                    container started less than one bar + slack ago
      STOPPED       every running read is 15m but nothing 15m is being
                    written past that allowance -- a lane not producing
      REVERTED      15m runs exist, have stopped, and every read is 1h
      NOT_FLIPPED   no 15m run ever, every read is 1h
      MIXED         the running reads disagree, or none reported
    """
    present = {k: v for k, v in reads.items() if v is not None}
    if runs and (now - runs[-1][1]).total_seconds() <= STOPPED_AFTER_SECONDS:
        return "FLIPPED"
    if present and all(v == LANE for v in present.values()):
        if started_at is not None and (now - started_at).total_seconds() < FIRST_BAR_DUE_SECONDS:
            return "FLIP_PENDING"
        return "STOPPED"
    if present and all(v == BASE_LANE for v in present.values()):
        return "REVERTED" if runs else "NOT_FLIPPED"
    return "MIXED"


def volume_readability(elapsed_h: float) -> str:
    """What a volume count at `elapsed_h` after a flip OR a revert can show.

    The dedup gate keys on (symbol, direction) with no timeframe, so cards
    sent on the other lane in the 12h before the change suppress this
    lane's for up to 12h after it. Hours 0-12 undercount by construction.
    """
    if elapsed_h < CARRYOVER_HOURS:
        return ("STRUCTURAL ONLY -- hours 0-12 after ANY flip or revert undercount by "
                "construction (dedup carry-over); these counts prove NOTHING about the bar")
    if elapsed_h < 24:
        return (f"hours 12-24 READABLE for volume -- window B holds "
                f"{elapsed_h - CARRYOVER_HOURS:.1f}h of its 12h so far")
    return "24h complete -- window B (hours 12-24) is the volume read"


def mtf_coverage(hours: Iterable[tuple[datetime, int, int]]) -> dict:
    """Share of directional predictions that carried a multi-timeframe read.

    `hours` is (hour, directional, missing). The MTF gate fails OPEN on a
    missing read, so a window below 100% sent cards no MTF gate had checked
    and its volume is inflated. Every hour below 100% is listed: an hour
    cut from the list is an hour nobody is told about.
    """
    rows = sorted(hours)
    n, missing = sum(r[1] for r in rows), sum(r[2] for r in rows)
    return {"n": n, "missing": missing, "covered": None if n == 0 else (n - missing) / n,
            "bad_hours": [r for r in rows if r[2] > 0]}


def mtf_coverage_note(cov: dict, ungated: int, sent: int) -> str:
    """One line, printed BESIDE the volume it qualifies."""
    if cov["covered"] is None:
        return "MTF read coverage: no directional predictions yet"
    head = (f"MTF read coverage {cov['covered']:.1%} ({cov['missing']} of {cov['n']} directional "
            f"predictions had none)")
    if not cov["missing"]:
        return f"{head}; 0 of {sent} cards sent without one"
    return (f"!! DEGRADED: {head}; {ungated} of {sent} cards went out with no MTF check, and volume "
            f"is inflated in "
            + ", ".join(f"{h.strftime('%m-%d %Hh')} {m}/{k}" for h, k, m in cov["bad_hours"]))


def bars_due(start: datetime, now: datetime, bar_s: int,
             write_slack_s: int = WRITE_SLACK_SECONDS) -> int:
    """Bar-opens on the epoch grid at or after `start` whose row is due by
    `now` -- i.e. whose close + write slack has passed."""
    first = -(-int(start.timestamp()) // bar_s) * bar_s
    last = (int(now.timestamp()) - bar_s - write_slack_s) // bar_s * bar_s
    return 0 if last < first else (last - first) // bar_s + 1


def flip_bar(bar_opens: Iterable[datetime], started_at: datetime | None,
             bar_s: int = LANE_SECONDS) -> datetime:
    """The bar-open that dates the flip, given the latest run's bar-opens.

    Normally the run's first. But a futures_poll child writes its last
    CLOSED bar the moment it starts, so right after a flip the run's first
    bar can have closed before the container started. No other pair has that
    bar, so dating the flip there makes BTC read one bar short. Only a bar
    that had JUST closed at the start is a catch-up; after any later restart
    the run's first bar is far older and still dates the flip.
    """
    opens = sorted(set(bar_opens))
    first = opens[0]
    if started_at is None or not 0 <= (started_at - first).total_seconds() - bar_s < bar_s:
        return first
    after = [t for t in opens if t + timedelta(seconds=bar_s) > started_at]
    return after[0] if after else first


def bars_behind(newest_open: datetime | None, now: datetime, bar_s: int,
                write_slack_s: int = WRITE_SLACK_SECONDS) -> int | None:
    """Due bars this pair has not written. None: it has never written one."""
    if newest_open is None:
        return None
    last_due = (int(now.timestamp()) - bar_s - write_slack_s) // bar_s * bar_s
    return max(0, (last_due - int(newest_open.timestamp())) // bar_s)


def staleness_verdict(c3_flagged: int | None, behind: dict[str, int | None],
                      joining: set[str], bars_since_start: int) -> tuple[str, list[str]]:
    """Whose fault is a stale pair? Returns (class, the pairs it names).

    The two causes of a C3 warning have OPPOSITE responses, so the rows
    themselves are read beside C3 rather than trusting either alone.

      TOO_EARLY       fewer than SUSTAINED_BARS have come due
      FRESH           rows on time, C3 says nothing
      BRIEF           behind, but not for SUSTAINED_BARS -> re-read
      UNCONFIRMED     C3 flags pairs whose rows are all on time -> it cleared
                      since C3's tick, or the DETECTOR is wrong. Not a revert
      SYMBOLS         sustained, on few pairs -> those symbols, not the lane
      FLEET           sustained, on more than BROAD_SHARE -> the LANE cannot
                      keep up (or stopped). Recommend revert
      DETECTOR_BLIND  sustained, and C3 says 0 -> the watchdog is not
                      watching. Same response as C3 silence

    `c3_flagged` is C3's own stale + never-reported count; None means C3 did
    not evaluate, which is NOT the same as C3 saying 0.
    """
    if bars_since_start < SUSTAINED_BARS:
        return "TOO_EARLY", []
    watched = {p: b for p, b in behind.items() if p not in joining}
    late = sorted(p for p, b in watched.items() if b is None or b >= SUSTAINED_BARS)
    if late:
        if c3_flagged == 0:
            return "DETECTOR_BLIND", late
        return ("FLEET" if len(late) > BROAD_SHARE * len(watched) else "SYMBOLS"), late
    brief = sorted(p for p, b in watched.items() if b)
    if brief:
        return "BRIEF", brief
    return ("UNCONFIRMED" if c3_flagged else "FRESH"), []


def low_side_reading(*, decisions: int, cleared: int, baseline: float,
                     regime: int, sent: int) -> str:
    """Why hours 12-24 are quiet: the bar, a gate, or neither.

    `cleared` counts distinct (symbol, direction) whose score verdict is
    "pass"; `baseline` is the same count on 1h in the same clock hours. The
    log records the score verdict even when another gate blocks first.

    BAR is asked FIRST, whatever the gates then did. A bar that lets two
    signals through, both stopped by the regime gate, is still a tight bar,
    and calling it REGIME would be the camouflage this exists to remove.
    """
    if not decisions:
        return "NO_DECISIONS"
    if cleared < baseline:
        return "BAR"
    if sent:
        return "CARDS"
    return "REGIME" if regime * 2 > cleared else "OTHER_GATE"


def parse_docker_time(raw: str | None) -> datetime | None:
    """docker's RFC3339Nano ('2026-12-06T15:47:12.123456789Z') to UTC."""
    if not raw:
        return None
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z", raw.strip())
    if not m:
        return None
    frac = (m.group(2) or "")[:6].ljust(6, "0")
    return datetime.fromisoformat(f"{m.group(1)}.{frac}").replace(tzinfo=timezone.utc)


def c3_predates_fleet(evaluated_at: object, snapshot_at: datetime | None) -> bool:
    """True when C3's last look is OLDER than the newest fleet snapshot.

    The fleet changes every ~7h and C3 reads it on its own 5-minute tick, so
    for minutes after a refresh the two differ with nothing wrong -- and a
    difference fires trigger 2, an IMMEDIATE revert. Anything unreadable is
    False: this may only excuse a mismatch it can prove is a race.
    """
    if snapshot_at is None or not isinstance(evaluated_at, str):
        return False
    try:
        seen = datetime.fromisoformat(evaluated_at)
    except ValueError:
        return False
    return seen.tzinfo is not None and seen < snapshot_at



def c3_reading(c3v: dict, independent: int, snapshot_at: datetime | None) -> tuple[bool | None, str, str]:
    """(match, label, section-[4] line) for C3's own heartbeat view.

    Three states, three words. Suppressed: C3 is in its boot grace and computed
    nothing. Looked before the newest fleet snapshot: the race c3_predates_fleet
    excuses, which clears on C3's next 5-minute tick. Otherwise its expected set
    is compared with the independent count. Calling the race "boot grace" made
    the probe contradict its own heartbeat line (2026-12-12 09:3xZ).
    """
    lane, expected = c3v.get("lane"), c3v.get("expected")
    if c3v.get("suppressed"):
        return (None, "in boot grace",
                f"RUNNING C3: lane {lane}, inside its {c3v.get('boot_grace_s')}s boot grace -- "
                "no expected set computed yet (not a mismatch)")
    if c3_predates_fleet(c3v.get("evaluated_at"), snapshot_at):
        snap = snapshot_at.isoformat() if snapshot_at is not None else None
        return (None, "looked before the newest fleet snapshot",
                f"RUNNING C3: lane {lane}, expected {expected} as of {c3v.get('evaluated_at')}, BEFORE "
                f"the fleet snapshot of {snap} -- not comparable until its next 5-minute tick "
                "(not a mismatch)")
    match = expected == independent and c3v.get("expected_timeframes") == [lane]
    label = "MATCH" if match else "MISMATCH"
    return (match, label,
            f"RUNNING C3: lane {lane}, expected {expected} on {c3v.get('expected_timeframes')} -> {label}")

def parse_env_lines(text: str | None) -> dict[str, str] | None:
    """KEY=VALUE lines; None when the workflow did not pass the block at all.

    The workflow always prefixes '#provided', so "provided, no keys set"
    ({}) stays distinct from "not provided" (None).
    """
    if text is None or "#provided" not in text:
        return None
    out: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _age(now: datetime, t: datetime | None) -> str:
    return "never" if t is None else f"{(now - t).total_seconds():.0f}s ago"


def _b64_env(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    try:
        return base64.b64decode(raw).decode("utf-8", "replace")
    except ValueError:
        return None


def known(details: dict, key: str) -> object:
    """A heartbeat value, or "n/a" when this beat does not carry it.

    futures_poll's periodic beat omits children_producing and dead_symbols
    (only its refresh beat has them). Rendering a missing dead list as 0
    would report "none dead" where the truth is "not reported" -- a check
    that cannot fail. A present empty list is a real 0.
    """
    if key not in details or details[key] is None:
        return "n/a (not in this beat)"
    v = details[key]
    return len(v) if isinstance(v, list) else v


def _flag(lane: object, target: str) -> str:
    return "  " if lane == target else "!!"


async def main() -> int:
    import sqlalchemy as sa

    from app.config import get_settings
    from app.db.session import get_session_factory

    now = datetime.now(timezone.utc)
    verdicts: list[str] = []
    print("=" * 100)
    print(f"LIVE LANE READ-BACK, PER SITE -- read-only. as-of {now.isoformat(timespec='seconds')}")
    print("=" * 100)

    # [0] docker, on the host -----------------------------------------------
    started_at = parse_docker_time(os.environ.get("LANE_CONTAINER_STARTED"))
    host_env = parse_env_lines(_b64_env("LANE_HOST_ENV_B64"))
    cont_env = parse_env_lines(_b64_env("LANE_CONTAINER_ENV_B64"))
    spawn: dict | None = None
    raw_spawn = _b64_env("LANE_SPAWN_B64")
    if raw_spawn:
        try:
            spawn = json.loads(raw_spawn)
        except ValueError:
            spawn = None
    print("[0] DOCKER, read on the host by the workflow (env_file: .env -> container env at CREATE)")
    print(f"    container started  {started_at} "
          f"({'not provided -- run via the ops-debug workflow' if started_at is None else _age(now, started_at)})")
    created_at = parse_docker_time(os.environ.get("LANE_CONTAINER_CREATED"))
    if created_at is not None and started_at is not None:
        print(f"    container created  {created_at}; restarts {os.environ.get('LANE_CONTAINER_RESTARTS', 'n/a')}")
        if (started_at - created_at).total_seconds() > 120:
            print("    !! STARTED long after CREATED: the process restarted without being recreated, so "
                  "the trial clock (created) and the warm-up clock (started) differ")
        a = created_at
        print(f"    TRIAL ANCHOR = container created (a restart moves `started`, never `created`). now = T+{(now - a).total_seconds() / 3600:.2f}h; "
              + "  ".join(f"T+{h:g}h {(a + timedelta(hours=h)).strftime('%m-%dT%H:%M:%SZ')}"
                          for h in (0.5, 6, 12, 24, 72)))
        print(f"    thin_orderbook can first fire ~{(started_at + timedelta(hours=60)).strftime('%m-%dT%H:%M')}Z "
              "(60h of process uptime: 744 bars needed, 504 seeded; any restart resets it)")
    lane_keys = ("LIVE_LANE_TIMEFRAME", "MIN_ENTRY_SCORE_LONG", "MIN_ENTRY_SCORE_SHORT")
    for key in lane_keys:
        h = "not provided" if host_env is None else host_env.get(key, "(unset -> code default)")
        c = "not provided" if cont_env is None else cont_env.get(key, "(unset -> code default)")
        mark = "" if host_env is None or cont_env is None or h == c else \
            "   !! .env and the container DISAGREE -- the container was not recreated from this .env"
        print(f"    {key:22s} host .env (DECLARED) = {h:24s} container env (CREATED) = {c}{mark}")
        if mark:
            verdicts.append(f"TRIGGER 3: {key} is {h!r} in .env but {c!r} in the running container "
                            "-> not recreated (`up -d`, not `restart`); read the running object")

    # [1] settings ----------------------------------------------------------
    st = get_settings()
    lane_setting = getattr(st, "LIVE_LANE_TIMEFRAME", "NOT_IN_SCHEMA (pre-step-4 code)")
    print()
    print("[1] SETTINGS, fresh interpreter in the container (the container's env -- NOT the running process)")
    print(f"    LIVE_LANE_TIMEFRAME           = {lane_setting}")
    print(f"    MIN_ENTRY_SCORE_LONG / SHORT  = {st.MIN_ENTRY_SCORE_LONG} / "
          f"{getattr(st, 'MIN_ENTRY_SCORE_SHORT', 'NOT_IN_SCHEMA')}")
    print(f"    TELEGRAM_DEDUP_COOLDOWN_HOURS = {st.TELEGRAM_DEDUP_COOLDOWN_HOURS}")

    sf = get_session_factory()
    async with sf() as s:
        # [2] the running objects' own reports ------------------------------
        print()
        print("[2] RUNNING OBJECT -- each site's OWN report")
        hb = {r.worker_name: r for r in (await s.execute(sa.text(
            "SELECT worker_name, beat_at, last_status, details FROM worker_heartbeats "
            "WHERE worker_name IN ('ws_keepalive_task', 'futures_poll_task', "
            "'healer_detector_task')"
        ))).all()}

        def _details(name: str) -> dict:
            r = hb.get(name)
            return r.details if r is not None and isinstance(r.details, dict) else {}

        for name in ("ws_keepalive_task", "futures_poll_task", "healer_detector_task"):
            r = hb.get(name)
            if r is None:
                print(f"    {name:22s} NO HEARTBEAT ROW")
                continue
            print(f"    {name:22s} beat {_age(now, r.beat_at):>12s}  status={r.last_status}")
        ka, fp = _details("ws_keepalive_task"), _details("futures_poll_task")
        c3v = _details("healer_detector_task").get("c3")
        c3v = c3v if isinstance(c3v, dict) and c3v else None
        print(f"    keepalive heartbeat    timeframe={ka.get('timeframe')} children={ka.get('children')}")
        print(f"    futures_poll heartbeat timeframe={fp.get('timeframe')} children={fp.get('children')} "
              f"producing={fp.get('children_producing')} dead={fp.get('dead_symbols')}")
        if c3v is None:
            print("    healer C3 view         ABSENT from its heartbeat (healer predates 2026-12-06, "
                  "or has not ticked) -- C3 falls back to a fresh-interpreter read in [4]")
        else:
            print(f"    healer C3 view         lane={c3v.get('lane')} boot_grace={c3v.get('boot_grace_s')}s "
                  f"suppressed={c3v.get('suppressed')} expected={c3v.get('expected')} "
                  f"evaluated={c3v.get('pairs_evaluated')} stale={c3v.get('stale')} "
                  f"never={c3v.get('never_reported')} at {c3v.get('evaluated_at')}")
        for site in SITES:
            ok, why = spawn_attests(spawn, site)
            sm = (spawn or {}).get(site, {})
            print(f"    {site:12s} start log  supervisor tf={sm.get('supervisor_tfs')} "
                  f"children tfs={sm.get('tfs')} pairs={sm.get('pairs')}  -> {why}")

        reads: dict[str, str | None] = {
            "keepalive heartbeat": ka.get("timeframe"),
            "futures_poll heartbeat": fp.get("timeframe"),
            "healer C3 view": None if c3v is None else c3v.get("lane"),
        }

        # [3] what is being written -----------------------------------------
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
        opens = [r[0] for r in (await s.execute(sa.text(
            "SELECT DISTINCT ts FROM predictions WHERE timeframe = :tf "
            "AND ts > now() - interval '30 days'"
        ), {"tf": LANE})).all()]
        runs = lane_runs(opens)
        state = lane_state(runs, now, reads, started_at)
        run_start, run_end = runs[-1] if runs else (None, None)
        target = LANE if state in ("FLIPPED", "FLIP_PENDING", "STOPPED") else BASE_LANE
        print(f"    {LANE} runs, 30d: {len(runs)} "
              f"{[(a.isoformat(timespec='minutes'), b.isoformat(timespec='minutes')) for a, b in runs[-3:]]}")
        print(f"    LANE STATE = {state}   (target lane for every read below: {target})")
        flip_at = (flip_bar([t for t in opens if t >= run_start], started_at)
                   if state == "FLIPPED" and run_start is not None else None)
        revert_at: datetime | None = None
        if state == "REVERTED" and run_end is not None:
            last_close = run_end + timedelta(seconds=LANE_SECONDS)
            revert_at = started_at if started_at is not None and started_at >= last_close else last_close
        # The singleton's lane = the timeframes of ITS rows whose bar CLOSED
        # after the last change. Its newest row overall would still show
        # the old lane right after a flip or a revert, before its first bar.
        change_ref = {"FLIPPED": started_at or flip_at, "REVERTED": revert_at,
                      "FLIP_PENDING": started_at}.get(state) or (now - timedelta(hours=2))
        btc_tfs = sorted(r[0] for r in (await s.execute(sa.text(
            "SELECT DISTINCT timeframe FROM predictions WHERE symbol = :b "
            "AND timeframe IN (:l, :bl) AND ts + CASE WHEN timeframe = :l "
            "THEN interval '15 minutes' ELSE interval '1 hour' END > :ref"
        ), {"b": SINGLETON, "l": LANE, "bl": BASE_LANE, "ref": change_ref})).all())
        btc_read = None if not btc_tfs else "+".join(btc_tfs)
        print(f"    {SINGLETON} rows whose bar closed after {change_ref.isoformat(timespec='minutes')}: "
              f"timeframes {btc_tfs or 'none yet'}")
        # Every query below runs in EVERY lane state, against a stand-in
        # time when its own does not exist yet. The ones that were guarded
        # by the state had never run against Postgres until the flip
        # happened, and one of them crashed on its first run.
        flip_ref, revert_ref = flip_at or now, revert_at or now
        stale_1h = tuple((await s.execute(sa.text(
            "SELECT count(*), count(DISTINCT symbol) FROM predictions "
            "WHERE timeframe = :b AND ts > :t"
        ), {"b": BASE_LANE, "t": flip_ref + timedelta(hours=1)})).one())
        if flip_at is not None:
            print(f"    FLIP: current run's first {LANE} bar open {flip_at} "
                  f"({(now - flip_at).total_seconds() / 3600:.1f}h ago)")
            print(f"    {BASE_LANE} rows written more than 1h after the flip: {stale_1h[0]} rows, "
                  f"{stale_1h[1]} symbols (must be 0 -- anything else is a worker left on {BASE_LANE})")

        # [4] healer C3 capacity --------------------------------------------
        print()
        print("[4] HEALER C3 -- its OWN view (heartbeat) against an INDEPENDENT fleet + singleton count")
        fleet = (await s.execute(sa.text(
            "SELECT cohort, count(DISTINCT symbol) FROM live_fleet_universe "
            "WHERE snapshot_at = (SELECT max(snapshot_at) FROM live_fleet_universe) "
            "GROUP BY cohort ORDER BY cohort"
        ))).all()
        fleet_rows = (await s.execute(sa.text(
            "SELECT DISTINCT symbol, cohort FROM live_fleet_universe "
            "WHERE snapshot_at = (SELECT max(snapshot_at) FROM live_fleet_universe)"
        ))).all()
        from app.ws.keepalive import to_pair

        fleet_pairs = {to_pair(r[0]) for r in fleet_rows}
        spot_pairs = {to_pair(r[0]) for r in fleet_rows
                      if r[1] in ("established_top20", "liquidity_added_spot")}
        fut_pairs = {to_pair(r[0]) for r in fleet_rows if r[1] == "futures_poll"}
        overlap = 1 if SINGLETON in fleet_pairs else 0
        independent = len(fleet_pairs) + 1 - overlap
        print(f"    fleet snapshot by cohort = {[(r[0], r[1]) for r in fleet]}")
        print(f"    independent expected = fleet {len(fleet_pairs)} + singleton 1 - overlap {overlap} "
              f"= {independent}")
        snaps = (await s.execute(sa.text(
            "SELECT snapshot_at, count(*) FROM live_fleet_universe WHERE snapshot_at > now() - interval '60 hours' "
            "GROUP BY 1 ORDER BY 1 DESC"
        ))).all()
        print("    fleet size, newest first: "
              + ", ".join(f"{t.strftime('%m-%d %H:%M')} {n}" for t, n in snaps[:9])
              + "  (30 days to 2026-12-11: 44-72, median 54)")
        snap_at = snaps[0][0] if snaps else None
        c3_lane = None if c3v is None else c3v.get("lane")
        c3_expected = None if c3v is None else c3v.get("expected")
        c3_match: bool | None = None
        c3_label = "no heartbeat view"
        if c3v is not None:
            c3_match, c3_label, c3_line = c3_reading(c3v, independent, snap_at)
            print(f"    {c3_line}")
        from app.healer import detectors

        fresh_tf = detectors._c3_lane_timeframe()
        fresh_expected = await detectors._load_expected_prediction_pairs(s)
        print(f"    fresh-interpreter C3 (the container's env, NOT the running healer): lane {fresh_tf}, "
              f"expected {len(fresh_expected)} on {sorted({tf for _x, tf in fresh_expected})}")
        if c3v is None:
            c3_lane = fresh_tf
            c3_match = (len(fresh_expected) == independent
                        and {tf for _x, tf in fresh_expected} == {fresh_tf})
        c3_findings = (await s.execute(sa.text(
            "SELECT severity, count(*) FROM healer_findings "
            "WHERE detector_name = 'per_symbol_prediction_freshness' "
            "AND detected_at > now() - interval '24 hours' GROUP BY severity ORDER BY severity"
        ))).all()
        print(f"    C3 findings, last 24h: {[(r[0], r[1]) for r in c3_findings] or 'none'}  "
              f"(beside {independent} expected pairs)")
        c3_crit_since_flip = (await s.execute(sa.text(
            "SELECT count(*) FROM healer_findings "
            "WHERE detector_name = 'per_symbol_prediction_freshness' "
            "AND severity = 'critical' AND detected_at >= :f"
        ), {"f": flip_ref})).scalar_one()
        if flip_at is not None:
            print(f"    C3 CRITICAL findings since the flip: {c3_crit_since_flip}")

        # [5] the singleton, exactly once -----------------------------------
        print()
        bar_s = LANE_SECONDS if target == LANE else BASE_LANE_SECONDS
        # After a revert the first 1h bar can OPEN before the revert and
        # close after it, so the window starts one 1h bar earlier.
        window_start = flip_at or (
            revert_at - timedelta(seconds=BASE_LANE_SECONDS) if revert_at is not None else None
        ) or (now - timedelta(hours=24))
        dup = (await s.execute(sa.text(
            "SELECT count(*) AS groups, "
            "count(*) FILTER (WHERE n > 1) AS dup, "
            "count(*) FILTER (WHERE n > 1 AND symbol = :b) AS btc_dup, "
            "count(*) FILTER (WHERE symbol = :b) AS btc_bars "
            "FROM (SELECT symbol, ts, count(*) AS n FROM predictions "
            "      WHERE timeframe = :tf AND ts >= :t GROUP BY symbol, ts) g"
        ), {"b": SINGLETON, "tf": target, "t": window_start})).one()
        due = bars_due(window_start, now, bar_s)
        attest = {site: spawn_attests(spawn, site) for site in SITES}
        once = "YES"
        if dup.btc_dup or any(ok is False for ok, _w in attest.values()):
            once = "NO"
        elif dup.btc_bars == 0:
            once = "NO ROWS"
        elif any(ok is None for ok, _w in attest.values()):
            once = "UNATTESTED"
        print(f"[5] {SINGLETON} EXACTLY ONCE on {target}, since {window_start.isoformat(timespec='minutes')}: {once}")
        print(f"    its bars written {dup.btc_bars} of {due} due; bar-opens with >1 row: {dup.btc_dup} "
              f"(all symbols: {dup.dup} of {dup.groups}; baseline {BASELINE_DUP_GROUPS})")
        ka_excluded = 1 if SINGLETON in spot_pairs else 0
        ka_expected = len(spot_pairs) - ka_excluded
        ka_children = ka.get("children")
        print(f"    keepalive: spot cohorts {len(spot_pairs)} - excluded {ka_excluded} (singleton) = "
              f"{ka_expected} expected; heartbeat children {ka_children}; unexplained "
              f"{'n/a' if ka_children is None else ka_children - ka_expected} "
              f"(+ = retained open positions or a duplicate; - = unresolved/failed spawns)")
        for site in SITES:
            print(f"    {site} start log: {attest[site][1]}")

        # [7]/[8] inputs, by state -------------------------------------------
        sends = (await s.execute(sa.text(
            "SELECT created_at, ts FROM dispatch_decisions "
            "WHERE timeframe = :tf AND outcome = 'sent_telegram' AND created_at >= :f "
            "ORDER BY created_at"
        ), {"tf": LANE, "f": flip_ref})).all()
        others = (await s.execute(sa.text(
            "SELECT outcome, count(*) FROM dispatch_decisions "
            "WHERE timeframe = :tf AND created_at >= :f GROUP BY outcome ORDER BY 2 DESC"
        ), {"tf": LANE, "f": flip_ref})).all()
        # CAST, or asyncpg infers the parameter's type from `- interval`
        # and refuses: "timestamp with time zone >= interval".
        carry = (await s.execute(sa.text(
            "SELECT count(*) FROM dispatch_decisions WHERE timeframe = :o "
            "AND outcome = 'sent_telegram' "
            "AND created_at >= CAST(:f AS timestamptz) - interval '12 hours' "
            "AND created_at < CAST(:f AS timestamptz)"
        ), {"o": BASE_LANE, "f": flip_ref})).scalar_one()
        newest = {r[0]: r[1] for r in (await s.execute(sa.text(
            "SELECT symbol, max(ts) FROM predictions WHERE timeframe = :tf "
            "AND ts > now() - interval '3 days' GROUP BY symbol"
        ), {"tf": target})).all()}
        snap = (await s.execute(sa.text(
            "SELECT DISTINCT snapshot_at FROM live_fleet_universe ORDER BY snapshot_at DESC LIMIT 2"
        ))).all()
        # C3's own joining grace: its staleness allowance + supervisor pickup.
        join_grace_s = detectors._c3_stale_after_seconds(bar_s) + detectors._c3_fleet_pickup_seconds()
        joining: set[str] = set()
        if len(snap) == 2 and (now - snap[0][0]).total_seconds() < join_grace_s:
            prev = {to_pair(r[0]) for r in (await s.execute(sa.text(
                "SELECT DISTINCT symbol FROM live_fleet_universe WHERE snapshot_at = :t"
            ), {"t": snap[1][0]})).all()}
            joining = (fleet_pairs - prev) - {SINGLETON}
        behind = {p: bars_behind(newest.get(p), now, bar_s)
                  for p in fleet_pairs | {SINGLETON}}
        closes_late = (await s.execute(sa.text(
            "SELECT ts, max(late) FILTER (WHERE had_prev) AS last_s, "
            "count(*) FILTER (WHERE NOT had_prev) AS catch_up "
            "FROM (SELECT d.ts, extract(epoch FROM d.created_at - d.ts) - :bar AS late, "
            "      EXISTS (SELECT 1 FROM predictions p WHERE p.symbol = d.symbol "
            "              AND p.timeframe = d.timeframe "
            "              AND p.ts = d.ts - make_interval(secs => :bar)) AS had_prev "
            "      FROM dispatch_decisions d WHERE d.timeframe = :tf "
            "      AND d.ts >= now() - interval '26 hours') x GROUP BY ts ORDER BY ts DESC LIMIT 24"
        ), {"tf": target, "bar": bar_s})).all()
        # Hours 12-24 after a flip; before one, the last 12h on the running
        # lane. Set beside 1h in the SAME clock hours on each of the 7 days
        # before that: 12h windows ending 12h before this one starts.
        low_from = (flip_at or now - timedelta(hours=24)) + timedelta(hours=CARRYOVER_HOURS)
        low_to = low_from + timedelta(hours=12)
        ok_rb = {"ok": '[{"gate": "min_score", "verdict": "pass"}]',
                 "rb": '[{"gate": "regime", "verdict": "block"}]'}
        low = (await s.execute(sa.text(
            "SELECT count(*) AS decisions, "
            "count(DISTINCT (symbol, direction)) "
            "  FILTER (WHERE gate_verdicts @> CAST(:ok AS jsonb)) AS cleared, "
            "count(DISTINCT (symbol, direction)) "
            "  FILTER (WHERE gate_verdicts @> CAST(:ok AS jsonb) "
            "  AND gate_verdicts @> CAST(:rb AS jsonb)) AS regime, "
            "count(*) FILTER (WHERE outcome = 'sent_telegram') AS sent "
            "FROM dispatch_decisions WHERE timeframe = :tf "
            "AND created_at >= :a AND created_at < :b"
        ), {"tf": target, "a": low_from, "b": low_to, **ok_rb})).one()
        base_end = low_from - timedelta(hours=12)
        by_day = {int(r.day): int(r.cleared) for r in (await s.execute(sa.text(
            "SELECT floor(extract(epoch FROM CAST(:e AS timestamptz) - created_at) / 86400) AS day, "
            "count(DISTINCT (symbol, direction)) AS cleared "
            "FROM dispatch_decisions WHERE timeframe = :o "
            "AND gate_verdicts @> CAST(:ok AS jsonb) "
            "AND created_at > CAST(:e AS timestamptz) - interval '7 days' "
            "AND created_at <= CAST(:e AS timestamptz) "
            "AND mod(CAST(extract(epoch FROM CAST(:e AS timestamptz) - created_at) AS numeric), 86400) < 43200 "
            "GROUP BY 1"
        ), {"o": BASE_LANE, "e": base_end, "ok": ok_rb["ok"]})).all()}
        # A day with none has no row; it is a zero, not a missing day.
        low_base = sorted(by_day.get(d, 0) for d in range(7))
        raw_bar = float(st.MIN_ENTRY_SCORE_LONG or 0)
        raw = (await s.execute(sa.text(
            "SELECT count(*) AS bars, "
            "count(*) FILTER (WHERE abs((layer_scores->>'static_score')::float8) >= :m) AS before, "
            "count(*) FILTER (WHERE abs(final_score) >= :m) AS after "
            "FROM predictions WHERE timeframe = :tf AND ts >= :a AND ts < :b"
        ), {"tf": target, "a": low_from, "b": low_to, "m": raw_bar})).one()
        rv: dict[str, object] = {}
        rv["rows_1h"] = tuple((await s.execute(sa.text(
            "SELECT count(*), count(DISTINCT symbol) FROM predictions "
            "WHERE timeframe = :b AND ts >= :r"
        ), {"b": BASE_LANE, "r": revert_ref - timedelta(seconds=BASE_LANE_SECONDS)})).one())
        rv["sent_1h"] = (await s.execute(sa.text(
            "SELECT count(*) FROM dispatch_decisions WHERE timeframe = :b "
            "AND outcome = 'sent_telegram' AND created_at >= :r"
        ), {"b": BASE_LANE, "r": revert_ref})).scalar_one()
        rv["suppressors_15m"] = (await s.execute(sa.text(
            "SELECT count(*) FROM dispatch_decisions WHERE timeframe = :tf "
            "AND outcome = 'sent_telegram' "
            "AND created_at >= CAST(:r AS timestamptz) - interval '12 hours' "
            "AND created_at < CAST(:r AS timestamptz)"
        ), {"tf": LANE, "r": revert_ref})).scalar_one()
        # [11] behaviour, per worker
        worker_rows = (await s.execute(sa.text(
            # predictions has no created_at: a bar that CLOSED after the
            # container started was written by this container.
            "SELECT symbol, symbol_source, ts, timeframe FROM predictions "
            "WHERE ts >= CAST(:t AS timestamptz) - interval '1 day' "
            "AND ts + CASE timeframe WHEN '15m' THEN interval '15 minutes' "
            "WHEN '1h' THEN interval '1 hour' ELSE interval '0' END > CAST(:t AS timestamptz)"
        ), {"t": started_at or now - timedelta(hours=2)})).all()
        newest_1h = {r[0]: r[1] for r in (await s.execute(sa.text(
            "SELECT symbol, max(ts) FROM predictions WHERE timeframe = :b "
            "AND ts > now() - interval '3 days' GROUP BY symbol"
        ), {"b": BASE_LANE})).all()}
        shadow_universe = (await s.execute(sa.text(
            "SELECT count(DISTINCT symbol) FROM asset_universe "
            "WHERE snapshot_at = (SELECT max(snapshot_at) FROM asset_universe)"
        ))).scalar_one()
        # [12] MTF health and the liquidity re-check, since the flip. A
        # directional prediction with no decision row was dropped by the
        # dispatch-time liquidity re-check, which logs and returns before
        # any gate; established_top20 skips the re-check and is the control.
        # "Cleared" adds the gate's own layer-2 boost / penalty.
        lane_since = flip_ref if flip_at is not None else now - timedelta(hours=24)
        mtf_by_hour = (await s.execute(sa.text(
            "SELECT date_trunc('hour', ts) AS h, count(*) AS n, "
            "count(*) FILTER (WHERE mtf_agreement IS NULL) AS missing "
            "FROM predictions WHERE timeframe = :tf AND ts >= :t "
            "AND direction IN ('LONG', 'SHORT') GROUP BY 1 ORDER BY 1 DESC"
        ), {"tf": target, "t": lane_since})).all()
        cov = mtf_coverage((r.h, r.n, r.missing) for r in mtf_by_hour)
        cards = (await s.execute(sa.text(
            "SELECT count(*) AS n, count(*) FILTER (WHERE p.mtf_agreement IS NULL) AS ungated "
            "FROM dispatch_decisions d JOIN predictions p ON p.symbol = d.symbol "
            "AND p.timeframe = d.timeframe AND p.ts = d.ts "
            "WHERE d.timeframe = :tf AND d.outcome = 'sent_telegram' AND d.ts >= :t"
        ), {"tf": target, "t": lane_since})).one()
        cov_note = mtf_coverage_note(cov, cards.ungated, cards.n)
        # How often layer 2 agrees, and whether that or the score moves the
        # count: the boost turns `bar` into `bar - boost` on the raw score
        # for any bar layer 2 agrees on.
        l2_rows = (await s.execute(sa.text(
            "SELECT p.timeframe = :tf AS lane, count(*) AS n, count(*) FILTER (WHERE l.agree) AS agree, "
            "count(*) FILTER (WHERE abs(p.final_score) >= :eff) AS high, "
            "count(*) FILTER (WHERE abs(p.final_score) >= :eff AND l.agree) AS high_agree, "
            "count(*) FILTER (WHERE abs(p.final_score) >= :eff AND p.ts >= :t) AS since "
            "FROM predictions p CROSS JOIN LATERAL (SELECT "
            "  (p.layer_scores->'2'->>'confidence')::float8 >= :mc "
            "  AND p.layer_scores->'2'->>'direction' = p.direction AS agree) l "
            "WHERE p.direction IN ('LONG', 'SHORT') AND p.symbol LIKE '%/%' AND ("
            "(p.timeframe = :tf AND p.ts >= :t) OR (p.timeframe = :b AND p.timeframe <> :tf "
            "AND p.ts >= CAST(:t AS timestamptz) - interval '30 days' AND p.ts < :t)) GROUP BY 1"
        ), {"tf": target, "b": BASE_LANE, "t": lane_since, "mc": float(st.PATTERN_BOOST_MIN_CONFIDENCE),
            "eff": raw_bar - (float(st.PATTERN_BOOST_AMOUNT) if st.PATTERN_BOOST_ENABLED else 0.0)})).all()
        cohort_rows = (await s.execute(sa.text(
            "SELECT p.symbol_source AS cohort, count(DISTINCT p.symbol) AS syms, "
            "count(*) AS directional, count(*) FILTER (WHERE d.id IS NULL) AS dropped, "
            "count(*) FILTER (WHERE m.clears) AS cleared, "
            "count(*) FILTER (WHERE m.clears AND d.id IS NULL) AS cleared_dropped, "
            "count(*) FILTER (WHERE m.clears AND abs(p.final_score) < :bar) AS needs_boost, "
            "count(*) FILTER (WHERE d.outcome = 'sent_telegram') AS sent "
            "FROM predictions p LEFT JOIN dispatch_decisions d ON d.symbol = p.symbol "
            "AND d.timeframe = p.timeframe AND d.ts = p.ts "
            "CROSS JOIN LATERAL (SELECT (p.layer_scores->'2'->>'confidence')::float8 >= :mc AS sure, "
            "  p.layer_scores->'2'->>'direction' AS dir) l "
            "CROSS JOIN LATERAL (SELECT abs(p.final_score) + CASE "
            "  WHEN l.sure AND l.dir = p.direction THEN :boost "
            "  WHEN l.sure AND l.dir IN ('LONG', 'SHORT') THEN -CAST(:pen AS float8) ELSE 0 END >= :bar "
            "  AS clears) m "
            "WHERE p.timeframe = :tf AND p.ts >= :t AND p.direction IN ('LONG', 'SHORT') "
            "GROUP BY 1 ORDER BY 1"
        ), {"tf": target, "t": lane_since, "bar": raw_bar, "mc": float(st.PATTERN_BOOST_MIN_CONFIDENCE),
            "boost": float(st.PATTERN_BOOST_AMOUNT) if st.PATTERN_BOOST_ENABLED else 0.0,
            "pen": float(st.PATTERN_PENALTY_AMOUNT) if st.PATTERN_BOOST_ENABLED else 0.0})).all()
        overdue = (await s.execute(sa.text(
            "SELECT count(*) FROM prediction_validations WHERE validated_at IS NULL "
            "AND unvalidatable_reason IS NULL AND target_ts <= now()"
        ))).scalar_one()
        if started_at is not None:
            boot_decisions = (await s.execute(sa.text(
                "SELECT ts, outcome, extract(epoch FROM created_at - ts) - :bar AS late "
                "FROM dispatch_decisions WHERE timeframe = :tf AND created_at >= :t "
                "ORDER BY created_at"
            ), {"tf": target, "bar": bar_s, "t": started_at})).all()
        else:
            boot_decisions = []

    # [6] per site, never aggregated -------------------------------------------
    print()
    print(f"[6] PER SITE (!! = not on the target lane {target})")
    ka_log = (spawn or {}).get("ws_keepalive") or {}
    fp_log = (spawn or {}).get("futures_poll") or {}
    rows: list[tuple[str, str, object, str, str]] = [
        ("host .env", "grep on the host (DECLARED)",
         None if host_env is None else host_env.get("LIVE_LANE_TIMEFRAME", BASE_LANE), "-", "-"),
        ("container env", "docker inspect (as CREATED)",
         None if cont_env is None else cont_env.get("LIVE_LANE_TIMEFRAME", BASE_LANE), "-", "-"),
        ("Settings", "fresh interpreter (NOT running)", lane_setting, "-", "-"),
        ("keepalive fleet", "its own heartbeat", ka.get("timeframe"), f"children {ka_children}",
         f"spot {len(spot_pairs)}, excluded {ka_excluded} (singleton), unexplained "
         f"{'n/a' if ka_children is None else ka_children - ka_expected}"),
        ("keepalive log", "its own start lines", (ka_log.get("supervisor_tfs") or [None])[-1],
         f"{ka_log.get('pairs')} pairs started, tfs {ka_log.get('tfs')}", attest["ws_keepalive"][1]),
        ("futures_poll fleet", "its own heartbeat", fp.get("timeframe"),
         f"children {fp.get('children')}, producing {known(fp, 'children_producing')}",
         f"cohort {len(fut_pairs)}, dead {known(fp, 'dead_symbols')}, unexplained "
         f"{'n/a' if fp.get('children') is None else fp.get('children') - len(fut_pairs)}"),
        ("futures_poll log", "its own start lines", (fp_log.get("supervisor_tfs") or [None])[-1],
         f"{fp_log.get('pairs')} pairs started, tfs {fp_log.get('tfs')}", attest["futures_poll"][1]),
        ("BTC singleton", "its rows closing after the change", btc_read,
         f"{dup.btc_bars} of {due} bars due", f"bar-opens with >1 row {dup.btc_dup}"),
        ("healer C3", "its own heartbeat view" if c3v is not None else "fresh interpreter (fallback)",
         c3_lane, f"expected {c3_expected if c3v is not None else len(fresh_expected)}",
         f"independent {independent}: "
         f"{'MATCH' if c3_match else (c3_label if c3_match is None else 'MISMATCH')}"),
    ]
    for site, via, lane, agg, excl in rows:
        print(f"    {_flag(lane, target)} {site:18s} {via:34s} lane={str(lane):7s} {agg:34s} {excl}")

    # ---- verdicts, by state ----------------------------------------------------
    print()
    if state == "FLIPPED" and flip_at is not None:
        vt = volume_trigger([r.created_at for r in sends], flip_at, now)
        reach = sum(n for o, n in others if o in ("sent_telegram", "suppressed_telegram_dedup"))
        supp = sum(n for o, n in others if o == "suppressed_telegram_dedup")
        print(f"[7] VOLUME, {LANE} decisions since the flip ({vt['elapsed_h']:.1f}h elapsed"
              f"{'' if vt['complete'] else ', 24h NOT yet complete'})")
        print(f"    READ AS: {volume_readability(vt['elapsed_h'])}")
        print(f"    carry-over: {carry} {BASE_LANE} cards sent in the 12h before the flip, each "
              f"suppressing its (symbol, direction) on {LANE} until 12h after it was sent")
        print(f"    all outcomes: {[(o, n) for o, n in others]}")
        print(f"    window A [0h,24h) sent = {vt['window_a']}   "
              f"window B [12h,24h) sent = {vt['window_b']} -> {vt['window_b_per_day']}/day   "
              f"last 24h sent = {vt['last_24h']}")
        print(f"    {cov_note}")
        print(f"    fleet {independent} pairs -> dedup ceiling {independent * 4}/day; "
              f"no weekend adjustment (1h cards run ~0.65x on Sat/Sun, 32 weekend days to 2026-12-06)")
        print(f"    dedup suppression = {supp}/{reach} reaching dedup "
              f"= {100.0 * supp / reach if reach else 0.0:.1f}%")
        lat = [(r.created_at - (r.ts + timedelta(seconds=LANE_SECONDS))).total_seconds()
               for r in sends if r.ts is not None]
        n_null_ts = sum(1 for r in sends if r.ts is None)
        med, p90 = percentile(lat, 0.5), percentile(lat, 0.9)
        closes = [r.ts + timedelta(seconds=LANE_SECONDS) for r in sends if r.ts is not None]
        share = off_hour_share(closes)
        print()
        print(f"[8] LATENCY, bar close -> decision row, {LANE} sends: n={len(lat)} "
              f"(excluded {n_null_ts} with no bar ts)")
        print(f"    median {med if med is None else round(med, 2)}s  p90 "
              f"{p90 if p90 is None else round(p90, 2)}s   (1h baseline, same stage: "
              f"{BASELINE_1H_MEDIAN_S}s / {BASELINE_1H_P90_S}s)")
        print(f"    share of sends on :15/:30/:45 closes = "
              f"{'n/a' if share is None else f'{share:.0%}'} (15m signature; 1h lane = 0%)")
        if vt["look"]:
            verdicts.append(
                f"TRIGGER 1 UNRESOLVED, not a revert signal: over {VOLUME_LOOK_PER_DAY} cards in a day. "
                "It stays unresolved until set against what 1h would have sent the same day "
                "(operator, 2026-12-11)"
            )
        if med is not None and med > LATENCY_INVESTIGATE_MEDIAN_S:
            verdicts.append(f"latency median {med:.1f}s > {LATENCY_INVESTIGATE_MEDIAN_S:.0f}s -> investigate")
        if share is not None and len(closes) >= 8 and share < MIN_OFF_HOUR_SHARE:
            verdicts.append("TRIGGER 3: sends are not coming off 15m closes -> flip did not take")
        if c3_lane != LANE:
            verdicts.append(f"TRIGGER 2 FIRED: C3 lane is {c3_lane}, not {LANE} -> RECOMMEND IMMEDIATE REVERT")
        elif c3_match is False:
            verdicts.append("TRIGGER 2 FIRED: C3's expected set != fleet + singleton "
                            "-> RECOMMEND IMMEDIATE REVERT")
        if c3_crit_since_flip:
            verdicts.append("TRIGGER 2 FIRED: C3 CRITICAL since the flip (the lane is not producing) "
                            "-> RECOMMEND IMMEDIATE REVERT")
        if stale_1h[0]:
            verdicts.append(f"TRIGGER 3: {stale_1h[0]} {BASE_LANE} rows more than 1h after the flip "
                            "-> a worker was left on 1h; read the running object")
    elif state == "REVERTED" and revert_at is not None:
        hrs = (now - revert_at).total_seconds() / 3600
        print(f"[7] REVERTED at ~{revert_at.isoformat(timespec='minutes')} ({hrs:.1f}h ago)")
        print("    DEDUP MIRROR: the gate keys on (symbol, direction) with no timeframe. The "
              f"{rv['suppressors_15m']} {LANE} cards sent in the 12h before the revert each suppress "
              f"their (symbol, direction) on {BASE_LANE} until 12h after they were sent. A quiet "
              f"{BASE_LANE} stream for up to 12h after a revert is the mirror of the flip's carry-over, "
              "NOT the revert failing. Read the revert from the lane reads and from 1h ROWS, never from sends.")
        print(f"    READ AS: {volume_readability(hrs)}")
        print(f"    {BASE_LANE} rows since the revert: {rv['rows_1h'][0]} rows, {rv['rows_1h'][1]} symbols "
              f"(beside {independent} expected; first due at the next :00 close + ~1 min)")
        print(f"    {BASE_LANE} cards sent since the revert: {rv['sent_1h']}")
        # (15m bars still being written after a revert cannot reach this
        # branch: an active 15m run reads as FLIPPED, and its 1h lane reads
        # then fail the per-site check below.)
        if (now - revert_at).total_seconds() > BASE_LANE_SECONDS + FIRST_BAR_DUE_SECONDS and not rv["rows_1h"][0]:
            verdicts.append(f"REVERT: no {BASE_LANE} rows over an hour after the revert -> the 1h lane is "
                            "not producing; read the running object")
    elif state == "STOPPED":
        verdicts.append(f"TRIGGER 2 FIRED: every running read is {LANE} but no {LANE} bar is being "
                        f"written (none within {FIRST_BAR_DUE_SECONDS}s of the container start, or "
                        f"the last run ended over {STOPPED_AFTER_SECONDS}s ago) -> the lane is not "
                        "producing -> RECOMMEND IMMEDIATE REVERT"
                        + ("" if started_at is not None else
                           " (container start NOT provided: if the flip is under 20 min old, "
                           "re-run via the workflow)"))
    elif state == "FLIP_PENDING" and started_at is not None:
        print(f"[7] FLIP PENDING: container started {_age(now, started_at)}; the first {LANE} rows are "
              f"due by {(started_at + timedelta(seconds=FIRST_BAR_DUE_SECONDS)).isoformat(timespec='seconds')}")
    elif state == "MIXED":
        verdicts.append(f"TRIGGER 3: the running reads disagree {reads} -> read the running object")

    # [9] stale pairs: whose fault -------------------------------------------
    since_start = bars_due(started_at or low_from, now, bar_s)
    c3_flagged = None
    if c3v is not None and not c3v.get("suppressed") and c3v.get("pairs_evaluated") is not None:
        c3_flagged = int(c3v.get("stale") or 0) + int(c3v.get("never_reported") or 0)
    cls, named = staleness_verdict(c3_flagged, behind, joining, since_start)
    spread: dict[str, int] = {}
    for pair, b in behind.items():
        k = ("joining" if pair in joining else "never" if b is None
             else f"{b} behind" if b < SUSTAINED_BARS else f"{SUSTAINED_BARS}+ behind")
        spread[k] = spread.get(k, 0) + 1
    print()
    print(f"[9] STALE PAIRS, read from the ROWS and set beside C3: {cls}"
          f"{'' if not named else ' ' + str(named[:12])}")
    print(f"    {len(behind)} pairs on {target}: {dict(sorted(spread.items()))}; C3 flags "
          f"{'n/a (did not evaluate)' if c3_flagged is None else c3_flagged}; "
          f"{since_start} bars due since the container started; joining grace {join_grace_s}s")
    done = [float(r.last_s) for r in closes_late if r.last_s is not None]
    print(f"    last decision row per close, newest {len(done)} closes: worst "
          f"{f'{max(done):.0f}s' if done else 'n/a'} of a {bar_s}s bar (1h baseline worst "
          f"{BASELINE_CLOSE_WORST_S:.0f}s, p99 {BASELINE_CLOSE_P99_S:.0f}s); excluded "
          f"{sum(r.catch_up for r in closes_late)} rows whose pair had no previous bar "
          "(a child just started: its first row is a catch-up)")
    # [10] the low side ------------------------------------------------------
    low_cls = ("NOT READABLE until 12h after the flip" if now < low_from else
               low_side_reading(decisions=low.decisions, cleared=low.cleared,
                                baseline=low_base[3], regime=low.regime, sent=low.sent))
    print()
    print(f"[10] LOW SIDE, {target} "
          f"{'hours 12-24 after the flip' if flip_at else 'last 12h, pre-flip'}: {low_cls}")
    print(f"    (symbol, direction) that cleared the score bar: {low.cleared} of {low.decisions} decisions "
          f"-> regime gate blocked {low.regime} of them -> {low.sent} cards sent")
    print(f"    1h in the same clock hours, the 7 days before: median {low_base[3]} cleared "
          f"(each day: {low_base})")
    print(f"    bars {raw.bars}: score at or above {raw_bar} BEFORE traps {raw.before}, after {raw.after}")
    print("    BAR = fewer cleared than 1h did: possible scale mismatch, whatever the gates then did. "
          "REGIME / OTHER_GATE = cleared as 1h does, then stopped.")
    if state == "FLIPPED" and flip_at is not None:
        if cls == "FLEET":
            verdicts.append(f"TRIGGER 2 FIRED: {len(named)} of {len(behind)} pairs are "
                            f"{SUSTAINED_BARS}+ bars behind -> the FLEET cannot keep up -> RECOMMEND REVERT")
        elif cls == "DETECTOR_BLIND":
            verdicts.append(f"TRIGGER 2 FIRED: {named} are {SUSTAINED_BARS}+ bars behind and C3 flags 0 "
                            "-> the watchdog is not watching -> RECOMMEND IMMEDIATE REVERT")
        elif cls == "SYMBOLS":
            verdicts.append(f"NOTE, not a revert: {named} are {SUSTAINED_BARS}+ bars behind; the rest of "
                            "the fleet is on time -> those symbols, not the lane")
        elif cls == "UNCONFIRMED":
            verdicts.append(f"NOTE, not a revert: C3 flags {c3_flagged} pairs but every row is on time -> "
                            "re-read after C3's next tick; if it repeats, the DETECTOR is wrong")
        if now >= low_to and low_cls in ("BAR", "NO_DECISIONS"):
            verdicts.append(f"LOW SIDE: {low.sent} cards in hours 12-24; {low.cleared} (symbol, direction) "
                            f"cleared the bar against 1h's {low_base[3]} -> POSSIBLE SCALE MISMATCH, not regime")
        elif now >= low_to and low_cls in ("REGIME", "OTHER_GATE"):
            verdicts.append(f"LOW SIDE: 0 cards in hours 12-24, but {low.cleared} (symbol, direction) cleared "
                            f"the bar ({low_cls}) -> a gate stopped them, not the bar")

    # [11] what each worker actually DOES --------------------------------------
    fetches = (spawn or {}).get("fetches") or {}
    print()
    print("[11] PER WORKER, BEHAVIOUR since the container started -- no setting is read here")
    off = off_hour_writers((r.symbol, r.symbol_source, r.ts) for r in worker_rows)
    for worker, want in (("keepalive", ka_expected), ("futures_poll", len(fut_pairs)), ("BTC singleton", 1)):
        mine = [r for r in worker_rows if worker_of(r.symbol, r.symbol_source) == worker]
        tfs: dict[str, int] = {}
        for r in mine:
            tfs[r.timeframe] = tfs.get(r.timeframe, 0) + 1
        got = off.get(worker, set())
        print(f"    {worker:14s} wrote bars opening at :15/:30/:45 for {len(got)} of {want} symbols; "
              f"rows by timeframe {tfs or 'none yet'}; newest bar open "
              f"{max((r.ts for r in mine), default=None)}")
    per_bar: dict[datetime, list] = {}
    for r in worker_rows:
        if r.symbol == SINGLETON:
            per_bar.setdefault(r.ts, []).append(r.timeframe)
    print(f"    {SINGLETON} rows per bar-open (no unique key, nothing de-duplicates before the insert): "
          + (", ".join(f"{t.strftime('%H:%M')}x{len(v)}{'' if v == [LANE] else str(v)}"
                       for t, v in sorted(per_bar.items())[-12:]) or "none yet"))
    print(f"    log, futures_poll's own polls by interval: {fetches.get('polls')} "
          f"symbols {fetches.get('poll_symbols')}")
    print(f"    log, startup seeds by market+interval: {fetches.get('seeds')} symbols "
          f"{fetches.get('seed_symbols')}; {SINGLETON} {fetches.get('singleton_seeds')} "
          f"(spot = live workers + the shadow worker's own symbols, asset_universe {shadow_universe})")
    try:
        socks = sum(established_to(Path(f).read_text(), STREAM_PORT)
                    for f in ("/proc/net/tcp", "/proc/net/tcp6"))
        want_socks = (ka_children or 0) + 1 + SHADOW_STREAMS
        print(f"    open websockets to the exchange stream: {socks}; expected {want_socks} = keepalive "
              f"{ka_children} + {SINGLETON} 1 + shadow {SHADOW_STREAMS} (one worker task holds one socket)")
    except OSError as exc:
        print(f"    open websockets: CANNOT READ ({exc})")
    old = [p for p in behind if newest_1h.get(p) is None
           or (now - newest_1h[p]).total_seconds() > 2 * BASE_LANE_SECONDS + WRITE_SLACK_SECONDS]
    print(f"    healer: a C3 still watching {BASE_LANE} would call {len(old)} of {len(behind)} pairs stale "
          f"right now; the running C3 says {'it has not evaluated yet' if c3_flagged is None else c3_flagged}")
    by_close: dict[datetime, list[float]] = {}
    outs: dict[str, int] = {}
    for r in boot_decisions:
        by_close.setdefault(r.ts, []).append(float(r.late))
        outs[r.outcome] = outs.get(r.outcome, 0) + 1
    print(f"    decisions since the container started: {outs or 'none yet'}")
    for t, v in sorted(by_close.items())[-6:]:
        print(f"      close {(t + timedelta(seconds=bar_s)).strftime('%m-%d %H:%M')}Z  n={len(v)}  "
              f"first {min(v):.0f}s  median {percentile(v, 0.5):.0f}s  last {max(v):.0f}s")

    print()
    print(f"[12] INPUTS AND FILTERS, {target}, {'since the flip' if flip_at else 'last 24h'}")
    print(f"    {cov_note}")
    print("    a PARTIAL failure is not counted above: each failed timeframe votes 0, which lowers agreement and "
          "SUPPRESSES cards; those are '[log] mtf fetch failures by timeframe'")
    for r in sorted(l2_rows, key=lambda r: not r.lane):
        print(f"    layer 2 agrees at confidence >= {st.PATTERN_BOOST_MIN_CONFIDENCE}, "
              f"{target + ' since the flip' if r.lane else BASE_LANE + ', 30 days before'}: {r.agree} of {r.n} "
              f"directional ({r.agree / r.n:.1%}); among |score| >= bar minus boost: {r.high_agree} of {r.high}"
              f"{f' ({r.high_agree / r.high:.1%})' if r.high else ''}")
    print("      (15m replay, 30 days: 67.4% of 92,338, and 94.3% of 1,628)")
    for r in cohort_rows:
        print(f"    {r.cohort:21s} {r.syms:3d} symbols  directional {r.directional:4d}, dropped by the liquidity "
              f"re-check {r.dropped:3d} | cleared {raw_bar}: {r.cleared:3d}, of which dropped {r.cleared_dropped}, "
              f"needing the L2 boost {r.needs_boost} | sent {r.sent}")
    print(f"    L2 boost {'ON' if st.PATTERN_BOOST_ENABLED else 'OFF'}: +{st.PATTERN_BOOST_AMOUNT} agree / "
          f"-{st.PATTERN_PENALTY_AMOUNT} oppose at layer-2 confidence >= {st.PATTERN_BOOST_MIN_CONFIDENCE}; "
          f"MTF_MIN_AGREEMENT_1H {st.MTF_MIN_AGREEMENT_1H}, MTF_HIGHER_TF_VETO {st.MTF_HIGHER_TF_VETO}")
    print(f"    validations overdue right now: {overdue} (the validator takes 100 per 60s tick)")

    # Every site that reported, except the two DECLARED/CREATED env reads
    # ([0] compares those against each other). A site that has not
    # reported yet (None) is not counted as wrong -- STOPPED and the
    # healer-heartbeat check own silence.
    wrong = {site: lane for site, _via, lane, _a, _e in rows
             if lane is not None and lane != target
             and site not in ("host .env", "container env")}
    if wrong and state in ("FLIPPED", "FLIP_PENDING", "REVERTED", "NOT_FLIPPED"):
        verdicts.append(f"TRIGGER 3: not every site is on {target}: {wrong} -> read the running object")
    if cov["missing"]:
        verdicts.append(f"NOT a revert trigger, TELL THE OPERATOR NOW: {cov_note}")
    if once == "NO":
        verdicts.append(f"TRIGGER 3: {SINGLETON} is NOT exactly once on {target} -> two writers on one "
                        "pair; read the running object")
    hb_heal = hb.get("healer_detector_task")
    if hb_heal is None or (now - hb_heal.beat_at).total_seconds() > 2 * HEALER_TICK_SECONDS \
            or hb_heal.last_status != "ok":
        verdicts.append("TRIGGER 2 FIRED: healer not reporting -> RECOMMEND IMMEDIATE REVERT")
    print()
    print("=" * 100)
    print(f"STATE {state}. VERDICTS: " + ("none fired" if not verdicts else ""))
    for v in verdicts:
        print(f"  !! {v}")
    print("=" * 100)
    return 0


if __name__ == "__main__":
    if "--spawn-log" in sys.argv:
        log_lines = sys.stdin.readlines()
        print(json.dumps({**spawn_log_summary(log_lines), "fetches": fetch_log_summary(log_lines)}))
        raise SystemExit(0)
    raise SystemExit(asyncio.run(main()))
