"""A timeframe the bot failed to read is UNKNOWN. It is not a vote.

Before 2026-12-11 an unread timeframe was recorded as a 0 vote, and that one
choice broke the MTF gate in both directions:

  nothing read  -> no agreement count at all -> the gate PASSED the card
                   unchecked (221 of 1,025 cards, 2026-11-10 to 12-11)
  some read     -> a dead timeframe counted as one that disagreed -> the gate
                   BLOCKED cards whose readable timeframes all agreed

The rule now: give the answer six read timeframes would have given, or hold
the card and say so. Never guess.
"""
from __future__ import annotations

import ast
import itertools
import pathlib
from types import SimpleNamespace
from typing import Any

import pytest

from app.config import Settings
from app.core.gates.entry_quality import evaluate_all_gates, open_position_gate
from app.core.scoring.mtf_confluence import (
    TIMEFRAMES,
    _compute_agreement_and_dominant,
    unread_timeframes,
)
from app.core.scoring.types import Direction
from app.trading.execution.dispatcher import SignalProposal, _apply_mtf_gate

HELD = "blocked_mtf_unread"


def _settings(minimum: int = 3, veto: bool = True, adx: bool = False,
              unread_blocks: bool = True) -> Settings:
    return Settings(
        database_url="postgresql://x", redis_url="redis://x",
        MTF_MIN_AGREEMENT_1H=minimum, MTF_HIGHER_TF_VETO=veto,
        ADX_GATE_ENABLED=adx, MIN_ADX_TREND_STRENGTH=25.0,
        MTF_UNREAD_BLOCKS=unread_blocks,
    )


def _proposal(
    directions: dict[str, int] | None, direction: str = "SHORT", **kw: Any,
) -> SignalProposal:
    sign = 1 if direction == "LONG" else -1
    base: dict[str, Any] = dict(
        symbol="SOL/USDT", timeframe="15m", direction=direction,
        entry_price=100.0, stop_loss_price=104.0, take_profit_price=92.0,
        confidence_pct=50.0, layer_summary={}, inputs_hash="a" * 64,
        entry_score=0.5 * sign,
        mtf_expected=True,
        mtf_directions=directions,
        mtf_agreement=(
            None if directions is None
            else sum(1 for v in directions.values() if v == sign)
        ),
    )
    base.update(kw)
    return SignalProposal(**base)


def _outcome(p: SignalProposal, s: Settings) -> str:
    r = _apply_mtf_gate(p, s)
    return "pass" if r is None else r.outcome


# --- the property ----------------------------------------------------------


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
@pytest.mark.parametrize("minimum", [0, 3, 5])
@pytest.mark.parametrize("veto", [True, False])
def test_the_answer_is_the_six_timeframe_answer_or_held(
    direction: str, minimum: int, veto: bool,
) -> None:
    """Exhaustive: every way to read 0-5 timeframes, every completion.

    Held exactly when the completions disagree. So a card is never lost to a
    timeframe that could not have mattered, and never sent on one that could.
    """
    s = _settings(minimum, veto)
    full = {
        votes: _outcome(_proposal(dict(zip(TIMEFRAMES, votes)), direction), s)
        for votes in itertools.product((-1, 0, 1), repeat=6)
    }
    assert HELD not in full.values(), "six read timeframes must never be held"

    partial_reads = [
        read for n in range(6) for read in itertools.combinations(range(6), n)
    ]
    sent: dict[tuple[Any, Any], set[bool]] = {}
    for votes, answer in full.items():
        for read in partial_reads:
            seen = tuple(votes[i] for i in read)
            sent.setdefault((read, seen), set()).add(answer == "pass")

    for (read, seen), answers in sent.items():
        got = _outcome(_proposal(
            {TIMEFRAMES[i]: v for i, v in zip(read, seen)}, direction,
        ), s)
        expected = (
            "held" if len(answers) == 2 else "sent" if True in answers
            else "blocked"
        )
        actual = {"pass": "sent", HELD: "held"}.get(got, "blocked")
        assert actual == expected, (read, seen, got, answers)
    assert len(sent) == 4**6 - 3**6    # every partial read, less the full ones


# --- the two failures the operator named -----------------------------------


def test_a_total_outage_holds_the_card() -> None:
    """Was: agreement None -> PASS. This is the 221 unchecked cards."""
    r = _apply_mtf_gate(_proposal(None), _settings())
    assert r is not None and r.outcome == HELD
    assert "6 of 6" in r.detail and "5m, 15m, 1h, 4h, 1d, 1w" in r.detail


def test_dead_timeframes_are_not_disagreement() -> None:
    """Was: 2 of 6 -> blocked_mtf_low_agreement, with nothing disagreeing."""
    r = _apply_mtf_gate(_proposal({"5m": -1, "15m": -1}), _settings())
    assert r is not None and r.outcome == HELD
    assert "4 of 6" in r.detail and "1h, 4h, 1d, 1w" in r.detail


def test_a_card_that_already_has_enough_agreement_is_still_sent() -> None:
    """One dead timeframe must not cost a card it could not have changed."""
    p = _proposal({"5m": -1, "15m": -1, "1h": -1, "4h": -1, "1d": -1})
    assert _apply_mtf_gate(p, _settings()) is None


def test_a_card_that_could_not_reach_the_bar_is_still_blocked() -> None:
    p = _proposal({"5m": 1, "15m": 1, "1h": 0, "4h": -1, "1d": 1})
    assert _outcome(p, _settings()) == "blocked_mtf_low_agreement"


def test_an_unread_weekly_could_complete_the_veto_so_the_card_is_held() -> None:
    p = _proposal({"5m": -1, "15m": -1, "1h": -1, "4h": -1, "1d": 1})
    assert _outcome(p, _settings()) == HELD
    assert _outcome(p, _settings(veto=False)) == "pass"


def test_a_veto_already_complete_fires_whatever_else_is_unread() -> None:
    p = _proposal({"5m": -1, "15m": -1, "1h": -1, "1d": 1, "1w": 1})
    assert _outcome(p, _settings()) == "blocked_mtf_higher_tf_veto"


# --- scope -----------------------------------------------------------------


def test_a_proposal_with_no_prediction_behind_it_is_not_held() -> None:
    """admin_test_trade never asks for an MTF read, so nothing is missing."""
    p = _proposal(None, mtf_expected=False)
    assert _apply_mtf_gate(p, _settings()) is None


def test_holding_is_what_an_unset_flag_does() -> None:
    assert Settings.model_fields["MTF_UNREAD_BLOCKS"].default is True


def test_the_rollback_flag_restores_the_old_behaviour_both_ways() -> None:
    s = _settings(unread_blocks=False)
    assert _outcome(_proposal(None), s) == "pass"
    assert (_outcome(_proposal({"5m": -1, "15m": -1}), s)
            == "blocked_mtf_low_agreement")


def test_every_proposal_the_app_builds_says_whether_it_expects_an_mtf_read() -> None:
    """mtf_expected defaults to False, so a construction site that forgets it
    would go out unchecked -- the original bug, silently reintroduced."""
    app = pathlib.Path(__file__).resolve().parents[3] / "app"
    sites = []
    for path in app.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call)
                    and getattr(node.func, "id", "") == "SignalProposal"):
                names = {k.arg for k in node.keywords}
                sites.append((path.name, "mtf_expected" in names))
    assert sorted(sites) == [("admin_test_trade.py", True), ("glue.py", True)]


def test_unread_timeframes_names_them_in_order() -> None:
    assert unread_timeframes(None) == TIMEFRAMES
    assert unread_timeframes({"1w": 0, "5m": 1}) == ("15m", "1h", "4h", "1d")
    assert unread_timeframes(dict.fromkeys(TIMEFRAMES, 0)) == ()


# --- the ADX gate reads the same six timeframes ------------------------------


def _adx_proposal(directions: dict[str, int], adx: dict[str, float]) -> SignalProposal:
    voters = {tf: adx[tf] for tf, v in directions.items() if v}
    return _proposal(
        directions, mtf_adx_by_tf=adx,
        mtf_dominant_tf=max(voters, key=lambda t: voters[t]) if voters else None,
    )


_FIVE = {"5m": -1, "15m": -1, "1h": -1, "4h": -1, "1d": -1}


def test_weak_trend_with_a_timeframe_unread_is_held_not_called_weak() -> None:
    """ADX is the strongest timeframe's, so the unread one could be it."""
    p = _adx_proposal(_FIVE, dict.fromkeys(_FIVE, 22.0))
    s = _settings(adx=True)
    assert open_position_gate(p, s).allow is True, "left to the MTF gate"
    r = _apply_mtf_gate(p, s)
    assert r is not None and r.outcome == HELD and "trend strength" in r.detail


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_an_unread_timeframe_is_neither_a_weak_trend_nor_a_strong_one(
    direction: str,
) -> None:
    """The exhaustive property again, through both gates with the ADX gate on.

    Each timeframe is no-vote, weak trend with the card, strong trend with
    it, or strong trend against it. Both errors would fail this: counting an
    unread timeframe as weak (a card lost) or as strong (a card sent).
    """
    s = _settings(adx=True)
    sign = 1 if direction == "LONG" else -1
    states = ((0, 10.0), (sign, 22.0), (sign, 30.0), (-sign, 30.0))

    def decide(read: dict[str, tuple[int, float]]) -> str:
        _, dominant = _compute_agreement_and_dominant(Direction(direction), read)
        p = _proposal(
            {tf: v for tf, (v, _) in read.items()} or None, direction,
            mtf_adx_by_tf={tf: a for tf, (_, a) in read.items()} or None,
            mtf_dominant_tf=dominant,
        )
        if not open_position_gate(p, s).allow:
            return "blocked"
        return {"pass": "sent", HELD: "held"}.get(_outcome(p, s), "blocked")

    partial_reads = [
        read for n in range(6) for read in itertools.combinations(range(6), n)
    ]
    possible: dict[tuple[Any, Any], set[str]] = {}
    for full in itertools.product(states, repeat=6):
        answer = decide(dict(zip(TIMEFRAMES, full)))
        for read in partial_reads:
            seen = tuple(full[i] for i in read)
            possible.setdefault((read, seen), set()).add(answer)

    assert set().union(*possible.values()) == {"sent", "blocked"}
    for (read, seen), answers in possible.items():
        got = decide({TIMEFRAMES[i]: x for i, x in zip(read, seen)})
        expected = answers.pop() if len(answers) == 1 else "held"
        assert got == expected, (read, seen, got)


def test_strong_trend_stands_whatever_is_unread() -> None:
    p = _adx_proposal(_FIVE, {**dict.fromkeys(_FIVE, 22.0), "1h": 25.0})
    s = _settings(adx=True)
    assert open_position_gate(p, s).allow is True
    assert _apply_mtf_gate(p, s) is None


def test_weak_trend_with_all_six_read_is_still_blocked() -> None:
    six = {**_FIVE, "1w": -1}
    p = _adx_proposal(six, dict.fromkeys(six, 22.0))
    d = open_position_gate(p, _settings(adx=True))
    assert d.allow is False and "blocked_low_trend_strength" in (d.reason or "")


def test_weak_trend_with_the_flag_off_is_blocked_as_before() -> None:
    p = _adx_proposal(_FIVE, dict.fromkeys(_FIVE, 22.0))
    d = open_position_gate(p, _settings(adx=True, unread_blocks=False))
    assert d.allow is False


def test_trend_strength_is_only_held_for_while_the_adx_gate_is_on() -> None:
    p = _adx_proposal(_FIVE, dict.fromkeys(_FIVE, 22.0))
    assert _apply_mtf_gate(p, _settings(adx=False)) is None


def test_no_trend_seen_yet_is_held_too_once_agreement_is_switched_off() -> None:
    """MTF_MIN_AGREEMENT_1H=0: nothing else would hold this one."""
    p = _adx_proposal(dict.fromkeys(_FIVE, 0), dict.fromkeys(_FIVE, 10.0))
    assert _outcome(p, _settings(minimum=0, veto=False, adx=True)) == HELD


def test_the_decision_log_does_not_call_an_undecided_trend_weak() -> None:
    signal = SimpleNamespace(
        direction="SHORT", entry_score=-0.5, mtf_dominant_tf="1h",
        mtf_adx_by_tf={"1h": 22.0}, mtf_unread=("1w",),
    )
    v = {g.gate: g for g in evaluate_all_gates(signal, _settings(adx=True))}
    assert v["adx"].verdict == "not_evaluated" and "1w" in v["adx"].reason
