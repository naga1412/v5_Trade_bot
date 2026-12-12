"""The read-back's trigger arithmetic, pinned to the pre-registration.

The triggers are pre-registered in
docs/superpowers/decisions/2026-12-06-15m-lane-rollback-triggers-preregistration.md.
These tests pin the arithmetic that evaluates them, so the trigger the
operator agreed to is the one the probe evaluates. Every expected value is
hand-derived.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import scripts.lane_readback as lane_readback
from scripts.lane_readback import (
    bars_behind,
    bars_due,
    c3_predates_fleet,
    c3_reading,
    established_to,
    fetch_log_summary,
    flip_bar,
    known,
    lane_runs,
    lane_state,
    low_side_reading,
    mtf_coverage,
    mtf_coverage_note,
    off_hour_share,
    off_hour_writers,
    parse_docker_time,
    parse_env_lines,
    percentile,
    spawn_attests,
    spawn_log_summary,
    staleness_verdict,
    volume_readability,
    volume_trigger,
)

FLIP = datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc)


def _at(hours: float) -> datetime:
    return FLIP + timedelta(hours=hours)


def test_percentile_is_postgres_percentile_cont() -> None:
    """Linear between closest ranks, as percentile_cont computes the baseline.

    [1,2,3,4]: median pos 1.5 -> 2.5; p90 pos 2.7 -> 3 + 0.7 = 3.7.
    """
    assert percentile([4.0, 1.0, 3.0, 2.0], 0.5) == 2.5
    assert abs(percentile([1.0, 2.0, 3.0, 4.0], 0.9) - 3.7) < 1e-12
    assert percentile([5.0], 0.9) == 5.0
    assert percentile([], 0.5) is None


def test_looks_ABOVE_40_not_at_it() -> None:
    """"> 40 cards/day" is the operator's wording: 40 does not, 41 does."""
    forty = [_at(1 + i * 0.1) for i in range(40)]
    assert volume_trigger(forty, FLIP, _at(30))["look"] is False
    assert volume_trigger(forty + [_at(5)], FLIP, _at(30))["look"] is True


def test_goes_on_watching_after_the_flips_own_day() -> None:
    """It used to stop for good 24 hours after the flip."""
    day_four = [_at(96 + i * 0.1) for i in range(41)]
    vt = volume_trigger(day_four, FLIP, _at(101))
    assert (vt["window_a"], vt["last_24h"], vt["look"]) == (0, 41, True)
    assert volume_trigger(day_four, FLIP, _at(125))["look"] is False


def test_cards_from_before_the_flip_never_count() -> None:
    before = [_at(-i * 0.1) for i in range(41)]
    assert volume_trigger(before, FLIP, _at(1))["look"] is False


def test_volume_alone_never_recommends_a_revert() -> None:
    """Amendment D: 40 a day is ordinary once the regime gate lifts."""
    src = Path(lane_readback.__file__).read_text(encoding="utf8")
    said = src[src.index('if vt["look"]:'):src.index("if med is not None and med >")]
    assert "UNRESOLVED, not a revert signal" in said
    assert "RECOMMEND" not in said


def test_window_B_catches_the_rate_DEDUP_CARRYOVER_hides_from_window_A() -> None:
    """The reason window B exists.

    Dedup has no timeframe in its key, so 1h sends from before the flip
    hold 15m sends down for up to 12h. Here hours 0-12 send nothing and
    hours 12-24 send 21: A = 21 (quiet), B = 21 -> 42/day (> 40, a look).
    At 20 in hours 12-24 -> 40/day, which is not.
    """
    late21 = [_at(12 + i * 0.5) for i in range(21)]
    vt = volume_trigger(late21, FLIP, _at(25))
    assert (vt["window_a"], vt["last_24h"]) == (21, 21)
    assert (vt["window_b"], vt["window_b_per_day"], vt["look"]) == (21, 42, True)
    assert volume_trigger(late21[:20], FLIP, _at(25))["look"] is False


def test_window_boundaries_are_half_open() -> None:
    """[flip, flip+24h) and [flip+12h, flip+24h).

    Sends at +0h, +12h and +24h exactly: A counts +0 and +12 (2);
    B counts +12 only (1); +24 is in neither.
    """
    vt = volume_trigger([_at(0), _at(12), _at(24)], FLIP, _at(30))
    assert (vt["window_a"], vt["window_b"]) == (2, 1)


def test_trigger_does_not_wait_for_the_24h_to_finish() -> None:
    """A flood is a flood in real time: 41 sends inside the first 6h are a
    look at 6h, with the 24h still incomplete."""
    vt = volume_trigger([_at(i * 0.1) for i in range(41)], FLIP, _at(6))
    assert vt["look"] is True
    assert vt["complete"] is False
    assert vt["elapsed_h"] == 6.0


def test_off_hour_share_is_the_15m_signature() -> None:
    """Closes at :00, :15, :30, :45 -> 3 of 4 off the hour. A 1h lane
    closes only on :00 -> 0."""
    closes = [FLIP + timedelta(minutes=m) for m in (0, 15, 30, 45)]
    assert off_hour_share(closes) == 0.75
    assert off_hour_share([FLIP, FLIP + timedelta(hours=1)]) == 0.0
    assert off_hour_share([]) is None


# ---- per-site read-back (2026-12-06, work order items 3 and 5) ------------

T0 = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)


def _m(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


_LOG = [
    "INFO app.ws.keepalive ws_keepalive: starting (tf=15m, refresh=3600s, hb=60s)",
    "INFO app.ws.keepalive ws_keepalive: starting ETH/USDT/15m (established_top20)",
    "INFO app.ws.keepalive ws_keepalive: starting SOL/USDT/15m (liquidity_added_spot)",
    # the same child again, after a drop and re-add: one pair, not two
    "INFO app.ws.keepalive ws_keepalive: starting ETH/USDT/15m (established_top20)",
    "INFO app.ws.futures_poll futures_poll: starting (tf=15m, refresh=3600s, hb=60s)",
    "INFO app.ws.futures_poll futures_poll: starting 1000PEPE/USDT/15m",
    # noise that names the singleton but is not a spawn
    "INFO app.ws.live_prediction dispatch BTC/USDT/15m -> sent_telegram: ok",
]


def test_spawn_log_counts_each_supervisors_own_children() -> None:
    """Hand-counted from _LOG: keepalive started ETH and SOL (ETH twice, one
    pair), futures_poll started 1000PEPE; both supervisors' own lines say
    15m; the dispatch line names BTC but spawned nothing."""
    assert spawn_log_summary(_LOG) == {
        "ws_keepalive": {"supervisor_tfs": ["15m"], "pairs": 2, "tfs": ["15m"],
                         "singleton_starts": 0},
        "futures_poll": {"supervisor_tfs": ["15m"], "pairs": 1, "tfs": ["15m"],
                         "singleton_starts": 0},
    }


def test_a_fleet_that_starts_the_singleton_is_caught_by_its_own_log() -> None:
    log = _LOG + ["INFO ws_keepalive: starting BTC/USDT/15m (established_top20)"]
    summary = spawn_log_summary(log)
    assert summary["ws_keepalive"]["singleton_starts"] == 1
    assert spawn_attests(summary, "ws_keepalive")[0] is False
    assert spawn_attests(summary, "futures_poll")[0] is True


def test_an_incomplete_log_attests_NOTHING() -> None:
    """Absence of an error is not evidence. With the supervisor's own start
    line missing (a truncated log, or one from the wrong container), the
    singleton's absence from it proves nothing -- None, not True."""
    no_supervisor = [ln for ln in _LOG if "(tf=" not in ln]
    summary = spawn_log_summary(no_supervisor)
    assert spawn_attests(summary, "ws_keepalive")[0] is None
    assert spawn_attests(None, "ws_keepalive")[0] is None
    assert spawn_attests(spawn_log_summary(_LOG), "ws_keepalive")[0] is True


def test_runs_split_on_a_gap_over_an_hour_so_a_reflip_is_its_own_run() -> None:
    """10:00-10:30, then 11:30 is 3600s after 10:30 (same run, <= 1h), then
    13:00 is 5400s after 11:30 (new run)."""
    opens = [_m(0), _m(15), _m(30), _m(90), _m(180), _m(195), _m(15)]
    assert lane_runs(opens) == [(_m(0), _m(90)), (_m(180), _m(195))]
    assert lane_runs([]) == []


_1H = {"keepalive heartbeat": "1h", "futures_poll heartbeat": "1h", "healer C3 view": "1h"}
_15 = {"keepalive heartbeat": "15m", "futures_poll heartbeat": "15m", "healer C3 view": "15m"}


def test_lane_state_reads_the_change_from_runs_and_running_reads() -> None:
    run = [(_m(0), _m(60))]
    # an active run: FLIPPED up to exactly 3600s after its newest bar-open
    assert lane_state(run, _m(120), _15, None) == "FLIPPED"
    assert lane_state(run, _m(120) + timedelta(seconds=1), _1H, None) == "REVERTED"
    # an active run is FLIPPED even with a site left on 1h -- the
    # per-site check, not the state, is what flags that site
    assert lane_state(run, _m(70), {**_15, "futures_poll heartbeat": "1h"}, None) == "FLIPPED"
    # no run: every read 1h -> NOT_FLIPPED; a site that did not report is
    # left out, not counted as disagreeing
    assert lane_state([], _m(0), _1H, None) == "NOT_FLIPPED"
    assert lane_state([], _m(0), {**_1H, "healer C3 view": None}, None) == "NOT_FLIPPED"
    assert lane_state([], _m(0), {k: None for k in _1H}, None) == "MIXED"
    assert lane_state([], _m(0), {**_1H, "keepalive heartbeat": "15m"}, None) == "MIXED"


def test_a_flip_with_no_15m_bar_yet_is_PENDING_for_one_bar_plus_300s_then_STOPPED() -> None:
    """900 + 300 = 1200s: started 1199s ago is pending, 1200s ago is a lane
    that is not producing. With no container start time, it cannot be
    called pending."""
    now = _m(60)
    assert lane_state([], now, _15, now - timedelta(seconds=1199)) == "FLIP_PENDING"
    assert lane_state([], now, _15, now - timedelta(seconds=1200)) == "STOPPED"
    assert lane_state([], now, _15, None) == "STOPPED"
    # a re-flip after a revert: the old run is long over
    assert lane_state([(_m(-600), _m(-500))], now, _15, now - timedelta(seconds=60)) == "FLIP_PENDING"


def test_volume_is_STRUCTURAL_ONLY_for_the_first_12h() -> None:
    assert volume_readability(11.99).startswith("STRUCTURAL ONLY")
    assert "prove NOTHING" in volume_readability(0.5)
    assert volume_readability(12.0).startswith("hours 12-24 READABLE")
    assert "6.0h of its 12h" in volume_readability(18.0)
    assert volume_readability(24.0).startswith("24h complete")


def test_bars_due_counts_bars_whose_close_plus_write_slack_has_passed() -> None:
    """15m from 10:15: at 11:02:00 the 10:45 bar closed at 11:00 and its
    row was due by 11:02 -> 10:15, 10:30, 10:45 = 3. One second earlier,
    10:45 is not yet due -> 2. An off-grid start rounds UP to the grid.
    1h from 10:00 at 12:02 -> 10:00 and 11:00 = 2."""
    assert bars_due(_m(15), _m(62), 900) == 3
    assert bars_due(_m(15), _m(62) - timedelta(seconds=1), 900) == 2
    assert bars_due(_m(10), _m(62), 900) == 3
    assert bars_due(_m(0), _m(122), 3600) == 2
    assert bars_due(_m(15), _m(20), 900) == 0


def test_docker_start_time_and_env_block_parse() -> None:
    assert parse_docker_time("2026-12-06T15:47:12.123456789Z") == datetime(
        2026, 12, 6, 15, 47, 12, 123456, tzinfo=timezone.utc)
    assert parse_docker_time("2026-12-06T15:47:12Z") == datetime(
        2026, 12, 6, 15, 47, 12, tzinfo=timezone.utc)
    assert parse_docker_time("") is None
    assert parse_docker_time("not a time") is None
    # "provided, nothing set" ({}) must stay distinct from "not provided" (None)
    assert parse_env_lines(None) is None
    assert parse_env_lines("LIVE_LANE_TIMEFRAME=15m") is None
    assert parse_env_lines("#provided\n") == {}
    assert parse_env_lines("#provided\nLIVE_LANE_TIMEFRAME=15m\nMIN_ENTRY_SCORE_LONG=0.44") == {
        "LIVE_LANE_TIMEFRAME": "15m", "MIN_ENTRY_SCORE_LONG": "0.44"}


def test_a_value_the_beat_does_not_carry_is_NOT_reported_as_zero() -> None:
    """futures_poll's periodic beat has no dead_symbols; "n/a", never 0.
    A present empty list is a real 0; a present list is its length."""
    assert known({"children": 7}, "dead_symbols") == "n/a (not in this beat)"
    assert known({"dead_symbols": []}, "dead_symbols") == 0
    assert known({"dead_symbols": ["A/USDT/15m", "B/USDT/15m"]}, "dead_symbols") == 2
    assert known({"children_producing": 6}, "children_producing") == 6



# --- the low side, and whose fault a stale pair is (Amendment C) ------------


def test_a_catch_up_bar_from_BEFORE_the_start_does_not_date_the_flip() -> None:
    """A futures_poll child writes its last CLOSED bar the moment it starts.

    Container starts 06:05. The child writes the 05:45 bar (closed 06:00,
    before the start), so the run's first bar-open is 05:45. The flip is
    dated at the first bar that CLOSED after the start: 06:00 (closes
    06:15). Dated at 05:45, BTC would read one bar short of due.
    """
    start = FLIP + timedelta(minutes=5)
    opens = [FLIP + timedelta(minutes=m) for m in (-15, 0, 15)]
    assert flip_bar(opens, start) == FLIP

    # A LATER restart must not re-date the flip: 5h on, the run's first bar
    # is far older than the start, so it is not a catch-up. Bars written
    # after that restart are there to be picked up wrongly.
    later = [*opens, FLIP + timedelta(hours=5)]
    assert flip_bar(later, FLIP + timedelta(hours=5)) == opens[0]
    # The bar closing exactly AT the start closed before any child ran.
    assert flip_bar(opens, FLIP) == FLIP
    # No start time known, or nothing after it yet: the run's own first bar.
    assert flip_bar(opens, None) == opens[0]
    assert flip_bar([opens[0]], start) == opens[0]


def test_bars_behind_counts_DUE_bars_not_written() -> None:
    """15m, read at 07:20, slack 120s.

    Bars whose close + 120s has passed: the 07:00 bar closes 07:15, due
    07:17 -> due. So the newest due bar-open is 07:00. A pair whose newest
    row is 07:00 is 0 behind; 06:45 is 1; 06:15 is 3. Read at 07:16 the
    07:00 bar is not due yet, so the newest due is 06:45 and a 06:45 row
    is 0 behind.
    """
    now = _at(1) + timedelta(minutes=20)  # 07:20
    assert bars_behind(_at(1), now, 900) == 0
    assert bars_behind(_at(0.75), now, 900) == 1
    assert bars_behind(_at(0.25), now, 900) == 3
    assert bars_behind(None, now, 900) is None
    assert bars_behind(_at(0.75), _at(1) + timedelta(minutes=16), 900) == 0
    # A row newer than the newest due bar is on time, never negative.
    assert bars_behind(_at(1.25), now, 900) == 0


def _fleet(behind: dict[int, int | None], n: int = 58) -> dict[str, int | None]:
    """n pairs, all 0 bars behind except the given indexes."""
    return {f"P{i}/USDT": behind.get(i, 0) for i in range(n)}


def test_staleness_says_WHOSE_fault_it_is_because_the_responses_are_opposite() -> None:
    """58 pairs; 'sustained' is 3 due bars missed; 'broad' is over 10% = 6+.

    10% of 58 is 5.8, so 6 late pairs are the fleet and 5 are symbols.
    """
    six = _fleet({i: 3 for i in range(6)})
    five = _fleet({i: 3 for i in range(5)})
    assert staleness_verdict(6, six, set(), 10)[0] == "FLEET"
    assert staleness_verdict(5, five, set(), 10)[0] == "SYMBOLS"
    # C3 flags pairs but every row is on time: not a lane fault.
    assert staleness_verdict(4, _fleet({}), set(), 10)[0] == "UNCONFIRMED"
    # Rows are 3 bars behind and C3 says nothing: the watchdog is blind.
    assert staleness_verdict(0, six, set(), 10)[0] == "DETECTOR_BLIND"
    assert staleness_verdict(0, five, set(), 10)[0] == "DETECTOR_BLIND"
    # C3 suppressed or silent (None) is not the same as C3 saying 0.
    assert staleness_verdict(None, six, set(), 10)[0] == "FLEET"
    # Behind, but not for 3 bars: brief.
    assert staleness_verdict(1, _fleet({0: 2}), set(), 10)[0] == "BRIEF"
    assert staleness_verdict(0, _fleet({0: 1}), set(), 10)[0] == "BRIEF"
    assert staleness_verdict(0, _fleet({}), set(), 10)[0] == "FRESH"


def test_a_JOINING_pair_is_not_counted_late() -> None:
    late = _fleet({i: 9 for i in range(6)})
    joining = {f"P{i}/USDT" for i in range(6)}
    assert staleness_verdict(0, late, joining, 10)[0] == "FRESH"
    # Five of the six joining leaves one late: a symbol, not the fleet.
    assert staleness_verdict(1, late, joining - {"P5/USDT"}, 10)[0] == "SYMBOLS"


def test_a_pair_that_never_wrote_is_late_once_three_bars_have_come_due() -> None:
    """Straight after a flip nothing has rows; that is not yet a fault."""
    never = _fleet({i: None for i in range(58)})
    assert staleness_verdict(None, never, set(), 2)[0] == "TOO_EARLY"
    assert staleness_verdict(58, never, set(), 3)[0] == "FLEET"


def test_the_low_side_separates_a_tight_bar_from_a_closed_gate() -> None:
    """A quiet stretch, four different causes, four different answers.

    The log records the score verdict even when another gate blocks first,
    so 'fewer cleared the bar than on 1h' and 'as many cleared it and the
    regime gate stopped them' are different facts about the same zero.
    """
    def read(**kw: int) -> str:
        return low_side_reading(**{"decisions": 900, "cleared": 40, "baseline": 20,
                                   "regime": 0, "sent": 0, **kw})

    assert read(cleared=0) == "BAR"
    assert read(cleared=19) == "BAR"
    # Level with 1h is not fewer than 1h.
    assert read(cleared=20, regime=20) == "REGIME"
    # 40 cleared, the regime gate stopped 38 of them.
    assert read(regime=38) == "REGIME"
    # 40 cleared, regime stopped few, still nothing sent: another gate.
    assert read(regime=5) == "OTHER_GATE"
    # Exactly half is not "most": it stays unexplained by regime.
    assert read(regime=20) == "OTHER_GATE"
    assert read(regime=21) == "REGIME"
    # No decisions at all is the lane not running, not a bar.
    assert read(decisions=0, cleared=0) == "NO_DECISIONS"
    assert read(sent=1) == "CARDS"


def test_a_closed_gate_cannot_CAMOUFLAGE_a_bar_that_is_too_tight() -> None:
    """The regime gate has been bear since 2026-11-25 and blocks most LONGs.

    Two signals clear a bar that let 20 through on 1h, and the regime gate
    stops both. "Regime" explains all of the zero and is the wrong answer.
    A card or two getting out does not change it either.
    """
    assert low_side_reading(decisions=2700, cleared=2, baseline=20, regime=2, sent=0) == "BAR"
    assert low_side_reading(decisions=2700, cleared=2, baseline=20, regime=0, sent=2) == "BAR"


def _kline(host: str, sym: str, tf: str, limit: int) -> str:
    path = "fapi/v1" if host == "fapi" else "api/v3"
    return (f"2026-12-11 06:57:40,1 INFO httpx: HTTP Request: GET https://{host}.binance.com/{path}/"
            f'klines?symbol={sym}&interval={tf}&limit={limit} "HTTP/1.1 200 OK"')


def test_the_interval_is_read_off_the_REQUEST_and_one_left_on_1h_shows() -> None:
    """Per-worker evidence: the URL that left the process, not the setting.

    ETH seeds 15m and SOL seeds 1h, so both intervals appear, one each. The
    two polls are one symbol on 15m. limit=80 is the scanner and limit=3 the
    validator: neither is a live worker, so neither may be counted.
    """
    got = fetch_log_summary([
        _kline("api", "ETHUSDT", "15m", 504), _kline("api", "SOLUSDT", "1h", 504),
        _kline("fapi", "XMRUSDT", "15m", 504),
        _kline("fapi", "XMRUSDT", "15m", 2), _kline("fapi", "XMRUSDT", "15m", 2),
        _kline("api", "ADAUSDT", "1h", 80), _kline("fapi", "XMRUSDT", "15m", 3),
        "ws_keepalive: starting ETH/USDT/15m (established_top20)",
    ])
    assert got["seeds"] == {"spot 15m": 1, "spot 1h": 1, "futures 15m": 1}
    assert got["polls"] == {"15m": 2}
    assert got["poll_symbols"] == {"15m": 1}


def test_a_SECOND_singleton_seed_is_counted_not_deduplicated() -> None:
    """Two BTC tasks seed twice. A set would hide exactly what this is for."""
    got = fetch_log_summary([_kline("api", "BTCUSDT", "15m", 504)] * 2)
    assert got["singleton_seeds"] == {"spot 15m": 2}
    assert got["seed_symbols"] == {"spot 15m": 1}


def test_sockets_are_counted_by_REMOTE_port_and_only_when_established() -> None:
    """9443 = 0x24E3. One worker task is one socket.

    Of the five rows: two are established to :9443; one is to :443; one is
    LOCAL :9443 (a server, not a stream); one to :9443 is TIME_WAIT (06).
    """
    rows = """  sl  local_address rem_address   st tx_queue
   0: 0A00000A:C001 0B00000B:24E3 01 00000000
   1: 0A00000A:C002 0B00000B:24E3 01 00000000
   2: 0A00000A:C003 0B00000B:01BB 01 00000000
   3: 0A00000A:24E3 0B00000B:C004 01 00000000
   4: 0A00000A:C005 0B00000B:24E3 06 00000000
"""
    assert established_to(rows, 9443) == 2


def test_only_an_OFF_hour_bar_is_evidence_of_a_15m_worker() -> None:
    """A :00 bar is what a 1h subscription writes too, so it proves nothing.

    BTC belongs to the singleton even though its cohort tag says
    established_top20 -- counted under keepalive it would hide a singleton
    still on 1h behind 40 healthy symbols.
    """
    at = lambda m: datetime(2026, 12, 11, 7, m, tzinfo=timezone.utc)  # noqa: E731
    got = off_hour_writers([
        ("ETH/USDT", "established_top20", at(15)), ("SOL/USDT", "liquidity_added_spot", at(0)),
        ("XMR/USDT", "futures_poll", at(30)), ("BTC/USDT", "established_top20", at(45)),
    ])
    assert got == {"keepalive": {"ETH/USDT"}, "futures_poll": {"XMR/USDT"},
                   "BTC singleton": {"BTC/USDT"}}


def test_no_query_leaves_asyncpg_to_guess_a_parameter_from_an_interval() -> None:
    """`:f - interval '12 hours'` makes asyncpg type :f AS an interval, and
    Postgres then refuses `timestamptz >= interval`. The first read after the
    flip died on exactly this: the query only ran once the lane had flipped.
    """
    src = Path(lane_readback.__file__).read_text(encoding="utf-8")
    assert re.findall(r":\w+\s*[-+]\s*interval", src) == []


def test_every_query_runs_in_EVERY_lane_state() -> None:
    """A query guarded by the lane state is first executed on the day it is
    needed. No execute() may sit under an `if flip_at` / `if revert_at`.
    """
    src = Path(lane_readback.__file__).read_text(encoding="utf-8").splitlines()
    guarded: list[str] = []
    for i, line in enumerate(src):
        m = re.match(r"( *)if (flip_at|revert_at) is not None:", line)
        if not m:
            continue
        for body in src[i + 1:]:
            if body.strip() and len(body) - len(body.lstrip()) <= len(m[1]):
                break
            if ".execute(" in body:
                guarded.append(f"line {i + 1}: {line.strip()}")
    assert guarded == []


def _hours(*missing: int) -> list[tuple[datetime, int, int]]:
    return [(FLIP + timedelta(hours=i), 50, m) for i, m in enumerate(missing)]


def test_mtf_coverage_counts_over_EVERY_hour_not_the_newest_few() -> None:
    """The wedge lasts hours to days. One blind hour at the START of a 30h
    window must still be reported at the end of it."""
    cov = mtf_coverage(_hours(50, *[0] * 29))
    assert (cov["n"], cov["missing"]) == (1500, 50)
    assert cov["covered"] == 1450 / 1500
    assert cov["bad_hours"] == [(FLIP, 50, 50)]


def test_a_degraded_window_says_so_WITH_the_cards_it_let_through() -> None:
    note = mtf_coverage_note(mtf_coverage(_hours(0, 20)), ungated=3, sent=7)
    assert note.startswith("!! DEGRADED")
    assert "80.0% (20 of 100" in note
    assert "3 of 7 cards went out with no MTF check" in note
    assert "12-07 07h 20/50" in note and "12-07 06h" not in note


def test_full_coverage_is_stated_not_silent() -> None:
    note = mtf_coverage_note(mtf_coverage(_hours(0, 0)), ungated=0, sent=4)
    assert note == ("MTF read coverage 100.0% (0 of 100 directional predictions had none); "
                    "0 of 4 cards sent without one")


def test_no_predictions_is_not_reported_as_full_coverage() -> None:
    assert mtf_coverage([])["covered"] is None
    assert "100" not in mtf_coverage_note(mtf_coverage([]), ungated=0, sent=0)


def test_the_hourly_mtf_query_carries_no_LIMIT() -> None:
    """It used to stop at 12 hours, so a 24h read could not see a blind
    hour older than that."""
    src = Path(lane_readback.__file__).read_text(encoding="utf-8")
    q = src[src.index("mtf_by_hour = "):src.index("cov = mtf_coverage(")]
    assert "LIMIT" not in q


def test_a_fleet_refresh_C3_has_not_seen_yet_is_not_a_revert() -> None:
    """The heartbeat's own format. Parsed with the docker parser it returns
    None, and the guard would never once have applied."""
    snap = datetime(2026, 12, 11, 7, 49, tzinfo=timezone.utc)
    assert c3_predates_fleet("2026-12-11T07:48:04+00:00", snap) is True
    assert c3_predates_fleet("2026-12-11T07:53:04+00:00", snap) is False


def test_the_race_excuse_never_covers_what_it_cannot_read() -> None:
    snap = datetime(2026, 12, 11, 7, 49, tzinfo=timezone.utc)
    assert c3_predates_fleet(None, snap) is False
    assert c3_predates_fleet("garbage", snap) is False
    assert c3_predates_fleet("2026-12-11T07:48:04", snap) is False
    assert c3_predates_fleet("2026-12-11T07:48:04+00:00", None) is False


# --- [4]: one reason per state (2026-12-12) ----------------------------------
# At 09:3xZ 12-12 the probe printed "inside its 1200s boot grace" while its own
# heartbeat line said suppressed=False, evaluated=50. C3 had looked at
# 09:24:57Z; the fleet snapshot was written at 09:26:09Z. That is the race
# c3_predates_fleet excuses, and it was being reported as a different state.
_SNAP = datetime(2026, 12, 12, 9, 26, 9, tzinfo=timezone.utc)


def _c3(**kw: object) -> dict:
    v: dict = {"lane": "15m", "suppressed": False, "boot_grace_s": 1200, "expected": 50,
               "expected_timeframes": ["15m"], "evaluated_at": "2026-12-12T09:24:57+00:00"}
    v.update(kw)
    return v


def test_a_C3_that_looked_before_the_snapshot_is_NOT_called_boot_grace() -> None:
    match, label, line = c3_reading(_c3(), 47, _SNAP)
    assert match is None
    assert "boot grace" not in label and "boot grace" not in line
    assert "before the newest fleet snapshot" in label
    assert "09:24:57" in line and "09:26:09" in line


def test_boot_grace_is_still_called_boot_grace() -> None:
    match, label, line = c3_reading(_c3(suppressed=True, expected=None), 47, _SNAP)
    assert match is None
    assert label == "in boot grace"
    assert "1200s boot grace" in line


def test_a_view_newer_than_the_snapshot_is_compared() -> None:
    after = "2026-12-12T09:29:57+00:00"
    assert c3_reading(_c3(evaluated_at=after, expected=47), 47, _SNAP)[:2] == (True, "MATCH")
    assert c3_reading(_c3(evaluated_at=after, expected=50), 47, _SNAP)[:2] == (False, "MISMATCH")
    wrong_tf = _c3(evaluated_at=after, expected=47, expected_timeframes=["1h"])
    assert c3_reading(wrong_tf, 47, _SNAP)[:2] == (False, "MISMATCH")


def test_boot_grace_wins_over_the_race_when_both_hold() -> None:
    """Suppressed means C3 computed nothing, whatever the timestamps say."""
    assert c3_reading(_c3(suppressed=True), 47, _SNAP)[1] == "in boot grace"


def test_section_4_and_the_summary_row_both_take_their_words_from_c3_reading() -> None:
    src = Path(lane_readback.__file__).read_text(encoding="utf-8")
    body = src[src.index("async def main"):]
    assert "c3_reading(" in body
    assert "'in boot grace' if c3_match is None" not in body
    assert "inside its {c3v.get('boot_grace_s')}s boot grace" not in body
