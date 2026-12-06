"""The 15m dispatch simulator must reproduce production's gate chain exactly.

Every expected count below is hand-derived from the production rule it
pins, not read off a first run. Each test names the rule and the line it
mirrors, so a divergence between the simulator and production shows up as
a named failure rather than as a plausible-looking dispatches/day figure.

The rules, and where production states them:

* score bar inclusive: ``entry_quality.py`` denies on ``score < threshold``
* dedup keyed on (symbol, DIRECTION), measured from the last actual SEND:
  ``telegram_dedup_gate.py`` reads ``MAX(sent_at)`` and suppresses when
  ``elapsed < cooldown`` -- a suppressed signal writes no ``sent_at`` and so
  does NOT extend the window
* mtf low agreement fails OPEN on None: ``dispatcher._apply_mtf_gate``
* higher-tf veto needs BOTH 1d and 1w opposed
* order: mtf gates run before dedup -- dedup sits at the Telegram send call
  site, after every other gate -- so a blocked signal never consumes a slot
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.core.gates.entry_quality import _check_min_score
from scripts.simulate_15m_dispatch import _veto, l2_effective_magnitude, simulate

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _row(sym, direction, score, hours, mtf=None, dirs=None):
    return {
        "symbol": sym, "direction": direction, "score": score,
        "opened_at": T0 + timedelta(hours=hours),
        "mtf_agreement": mtf, "dirs": dirs,
    }


def test_score_bar_is_INCLUSIVE() -> None:
    """``score < threshold`` denies, so exactly-at-threshold passes.

    Hand-derived at T=0.36 over [0.29, 0.30, 0.36, 0.50] on four distinct
    symbols (no dedup interaction): 0.36 and 0.50 pass -> 2 candidates,
    2 sent.
    """
    rows = [_row(f"S{i}", "LONG", sc, i) for i, sc in enumerate((0.29, 0.30, 0.36, 0.50))]
    res = simulate(rows, 0.36)
    assert res["candidates"] == 2, res
    assert res["sent"] == 2, res


def test_dedup_window_is_measured_from_the_last_SEND_not_the_last_signal() -> None:
    """A suppressed signal must not push the cooldown out.

    Production keys on MAX(telegram_signals.sent_at), and a suppressed
    signal writes no row there. One symbol+direction at hours 0, 11.9,
    12.0, 25, cooldown 12h, hand-derived:

      h=0     sent            (last send = 0)
      h=11.9  11.9 < 12  ->  suppressed   (last send stays 0)
      h=12.0  12.0 < 12 is False -> sent  (last send = 12)
      h=25    13 >= 12       -> sent

    -> sent 3, suppressed 1. If suppressions moved the clock, h=12.0 would
    be 0.1h after h=11.9 and be suppressed too -- sent 2.
    """
    rows = [_row("AAA", "LONG", 0.5, h) for h in (0.0, 11.9, 12.0, 25.0)]
    res = simulate(rows, 0.30)
    assert (res["sent"], res["suppressed"], res["reaching_dedup"]) == (3, 1, 4), res


def test_dedup_is_keyed_on_symbol_AND_direction() -> None:
    """A direction reversal is new information and always sends.

    telegram_dedup_gate.py: "a direction reversal ... must always send,
    independent of how recently the OPPOSITE direction last sent". AAA LONG
    h0, AAA SHORT h1, BBB LONG h1 -- three distinct keys -> 3 sent, 0
    suppressed.
    """
    rows = [_row("AAA", "LONG", 0.5, 0), _row("AAA", "SHORT", 0.5, 1),
            _row("BBB", "LONG", 0.5, 1)]
    res = simulate(rows, 0.30)
    assert (res["sent"], res["suppressed"]) == (3, 0), res
    assert res["sent_symbols"] == 2, res


def test_mtf_low_agreement_blocks_below_3_and_FAILS_OPEN_on_none() -> None:
    """mtf_agreement < 3 blocks; exactly 3 passes; None passes (fail-open).

    Three distinct symbols, hand-derived: mtf=2 blocked, mtf=3 and
    mtf=None sent -> mtf_low 1, sent 2.
    """
    rows = [_row("A", "LONG", 0.5, 0, mtf=2), _row("B", "LONG", 0.5, 1, mtf=3),
            _row("C", "LONG", 0.5, 2, mtf=None)]
    res = simulate(rows, 0.30)
    assert (res["mtf_low"], res["sent"]) == (1, 2), res


def test_higher_tf_veto_needs_BOTH_1d_and_1w_opposed() -> None:
    """One opposed timeframe is not a veto; both are.

    Hand-derived over five rows on distinct symbols:
      LONG  1d<0 1w<0  -> veto
      LONG  1d<0 1w>0  -> pass
      SHORT 1d>0 1w>0  -> veto
      SHORT 1d<0 1w<0  -> pass  (agrees with SHORT)
      LONG  dirs=None  -> pass  (cannot evaluate)
    -> veto 2, sent 3.
    """
    rows = [
        _row("A", "LONG", 0.5, 0, dirs={"1d": -1, "1w": -1}),
        _row("B", "LONG", 0.5, 1, dirs={"1d": -1, "1w": 1}),
        _row("C", "SHORT", 0.5, 2, dirs={"1d": 1, "1w": 1}),
        _row("D", "SHORT", 0.5, 3, dirs={"1d": -1, "1w": -1}),
        _row("E", "LONG", 0.5, 4, dirs=None),
    ]
    res = simulate(rows, 0.30)
    assert (res["veto"], res["sent"]) == (2, 3), res
    assert _veto("LONG", {"1d": 0, "1w": -1}) is False  # zero is not opposed


def test_a_gate_blocked_signal_never_consumes_a_dedup_slot() -> None:
    """Dedup runs LAST, so a signal the mtf gate blocked leaves no send behind.

    AAA LONG at h0 with mtf=1 (blocked), then AAA LONG at h1 with mtf=4.
    The blocked one never reached the send call site, so the h1 signal has
    no prior send and is SENT. If dedup ran before the mtf gate it would
    record h0 and suppress h1 -- sent 0.
    """
    rows = [_row("AAA", "LONG", 0.5, 0, mtf=1), _row("AAA", "LONG", 0.5, 1, mtf=4)]
    res = simulate(rows, 0.30)
    assert (res["mtf_low"], res["sent"], res["suppressed"]) == (1, 1, 0), res


# ---- the per-bar 1h replay: L2 applied exactly as the gate applies it ----

_L2 = {"enabled": True, "min_conf": 0.6, "boost": 0.10, "penalty": 0.15}


def test_l2_boost_and_penalty_hand_derived() -> None:
    """Each line is the gate's arithmetic done by hand at min_conf 0.6.

      LONG  +0.27, L2 LONG  0.60 -> agrees at exactly min conf: 0.27+0.10 = 0.37
      LONG  +0.50, L2 SHORT 0.90 -> opposes: 0.50-0.15 = 0.35
      LONG  +0.50, L2 NEUTRAL 0.90 -> NEUTRAL never opposes: 0.50
      LONG  +0.27, L2 LONG  0.59 -> below min conf, no boost: 0.27
      SHORT -0.27, L2 SHORT 0.70 -> magnitude 0.27, agrees: 0.37
      SHORT -0.40, L2 LONG  0.70 -> magnitude 0.40, opposes: 0.25
      LONG  +0.95, L2 LONG  0.90 -> clamped at 1.0
      LONG  +0.27, L2 missing    -> 0.27
      LONG  +0.27, boost disabled, L2 LONG 0.9 -> 0.27
    """
    f = l2_effective_magnitude
    assert f("LONG", 0.27, "LONG", 0.60, **_L2) == pytest.approx(0.37)
    assert f("LONG", 0.50, "SHORT", 0.90, **_L2) == pytest.approx(0.35)
    assert f("LONG", 0.50, "NEUTRAL", 0.90, **_L2) == pytest.approx(0.50)
    assert f("LONG", 0.27, "LONG", 0.59, **_L2) == pytest.approx(0.27)
    assert f("SHORT", -0.27, "SHORT", 0.70, **_L2) == pytest.approx(0.37)
    assert f("SHORT", -0.40, "LONG", 0.70, **_L2) == pytest.approx(0.25)
    assert f("LONG", 0.95, "LONG", 0.90, **_L2) == pytest.approx(1.0)
    assert f("LONG", 0.27, None, None, **_L2) == pytest.approx(0.27)
    assert f("LONG", 0.27, "LONG", 0.90, **{**_L2, "enabled": False}) == pytest.approx(0.27)


def test_l2_replay_passes_EXACTLY_where_the_production_gate_passes() -> None:
    """Pass/fail must equal _check_min_score's own verdict, cell by cell.

    The replay's whole claim is that it applies the bar the way the gate
    does. So it is checked against the gate itself over every combination
    of direction, score, L2 direction, L2 confidence and bar, including the
    float boundaries (0.26 + 0.10 vs 0.36; 0.51 - 0.15 vs 0.36) where a
    reordered expression would flip a verdict.
    """
    cells = 0
    for direction in ("LONG", "SHORT"):
        for mag in (0.20, 0.26, 0.30, 0.36, 0.45, 0.51, 0.95):
            score = mag if direction == "LONG" else -mag
            for l2_dir in (None, "LONG", "SHORT", "NEUTRAL"):
                for l2_conf in (None, 0.59, 0.6, 0.9):
                    for bar in (0.30, 0.36, 0.40):
                        settings = SimpleNamespace(
                            PATTERN_BOOST_ENABLED=True,
                            PATTERN_BOOST_MIN_CONFIDENCE=0.6,
                            PATTERN_BOOST_AMOUNT=0.10,
                            PATTERN_PENALTY_AMOUNT=0.15,
                            MIN_ENTRY_SCORE_LONG=bar,
                            MIN_ENTRY_SCORE_SHORT=bar,
                        )
                        signal = SimpleNamespace(
                            entry_score=score, layer2_direction=l2_dir,
                            layer2_confidence=l2_conf,
                        )
                        gate_passes = not _check_min_score(direction, signal, settings).blocked
                        replay_passes = l2_effective_magnitude(
                            direction, score, l2_dir, l2_conf, **_L2) >= bar
                        assert replay_passes == gate_passes, (
                            direction, score, l2_dir, l2_conf, bar)
                        cells += 1
    assert cells == 2 * 7 * 4 * 4 * 3
