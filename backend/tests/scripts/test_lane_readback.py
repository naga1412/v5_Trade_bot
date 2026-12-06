"""The read-back's trigger arithmetic, pinned to the pre-registration.

The triggers are pre-registered in
docs/superpowers/decisions/2026-12-06-15m-lane-rollback-triggers-preregistration.md.
These tests pin the arithmetic that evaluates them, so the trigger the
operator agreed to is the one the probe evaluates. Every expected value is
hand-derived.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from scripts.lane_readback import off_hour_share, percentile, volume_trigger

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


def test_window_A_fires_ABOVE_40_not_at_it() -> None:
    """"> 40 cards/day" is the operator's wording: 40 does not fire, 41 does."""
    forty = [_at(1 + i * 0.1) for i in range(40)]
    assert volume_trigger(forty, FLIP, _at(30))["fired_a"] is False
    assert volume_trigger(forty + [_at(5)], FLIP, _at(30))["fired_a"] is True


def test_window_B_catches_the_rate_DEDUP_CARRYOVER_hides_from_window_A() -> None:
    """The reason window B exists.

    Dedup has no timeframe in its key, so 1h sends from before the flip
    hold 15m sends down for up to 12h. Here hours 0-12 send nothing and
    hours 12-24 send 21: A = 21 (quiet), B = 21 -> 42/day (> 40, fires).
    At 20 in hours 12-24 -> 40/day, which does not fire.
    """
    late21 = [_at(12 + i * 0.5) for i in range(21)]
    vt = volume_trigger(late21, FLIP, _at(25))
    assert (vt["window_a"], vt["fired_a"]) == (21, False)
    assert (vt["window_b"], vt["window_b_per_day"], vt["fired_b"]) == (21, 42, True)
    assert volume_trigger(late21[:20], FLIP, _at(25))["fired_b"] is False


def test_window_boundaries_are_half_open() -> None:
    """[flip, flip+24h) and [flip+12h, flip+24h).

    Sends at +0h, +12h and +24h exactly: A counts +0 and +12 (2);
    B counts +12 only (1); +24 is in neither.
    """
    vt = volume_trigger([_at(0), _at(12), _at(24)], FLIP, _at(30))
    assert (vt["window_a"], vt["window_b"]) == (2, 1)


def test_trigger_does_not_wait_for_the_24h_to_finish() -> None:
    """A flood is a flood in real time: 41 sends inside the first 6h fire
    at 6h, with the 24h still incomplete."""
    vt = volume_trigger([_at(i * 0.1) for i in range(41)], FLIP, _at(6))
    assert vt["fired_a"] is True
    assert vt["complete"] is False
    assert vt["elapsed_h"] == 6.0


def test_off_hour_share_is_the_15m_signature() -> None:
    """Closes at :00, :15, :30, :45 -> 3 of 4 off the hour. A 1h lane
    closes only on :00 -> 0."""
    closes = [FLIP + timedelta(minutes=m) for m in (0, 15, 30, 45)]
    assert off_hour_share(closes) == 0.75
    assert off_hour_share([FLIP, FLIP + timedelta(hours=1)]) == 0.0
    assert off_hour_share([]) is None
