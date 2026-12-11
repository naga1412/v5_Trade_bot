"""Trigger 1 as a share: 15m cards against what 1h would have sent the same day."""
from __future__ import annotations

import pytest

from scripts.lane_share import cards_1h, read_scored, share_of_1h, verdict

H = 3600
DAY = 24 * H


def bar(hour: int, score: float, sym: str = "BTC", way: str | None = None,
        l2: str = "NEUTRAL", conf: float = 0.0) -> tuple:
    """A 1h bar that OPENS at `hour`, so its card is an hour later."""
    way = way or ("LONG" if score > 0 else "SHORT")
    return (sym, "1h", hour * H, score, score, way, l2, conf)


def count(*rows: tuple, regime: str = "neutral") -> int:
    always = dict.fromkeys(("BTC", "ETH"), set(range(-24, 48)))
    return cards_1h(list(rows), always, regime, 0, DAY)


def test_the_1h_bar_is_036() -> None:
    assert count(bar(1, 0.36)) == 1
    assert count(bar(1, 0.3599)) == 0


def test_layer_2_agreement_counts_towards_the_bar() -> None:
    assert count(bar(1, 0.26, l2="LONG", conf=0.6)) == 1
    assert count(bar(1, 0.40, l2="SHORT", conf=0.6)) == 0


def test_a_neutral_bar_is_never_a_card() -> None:
    assert count(bar(1, 0.9, way="NEUTRAL")) == 0


def test_a_pair_sends_one_card_a_side_every_12_hours() -> None:
    assert count(bar(1, 0.5), bar(5, 0.5), bar(12, 0.5)) == 1
    assert count(bar(1, 0.5), bar(13, 0.5)) == 2
    assert count(bar(1, 0.5), bar(2, -0.5), bar(2, 0.5, sym="ETH")) == 3


def test_a_card_sent_before_the_day_still_blocks_one_inside_it() -> None:
    assert count(bar(-3, 0.5), bar(2, 0.5)) == 0


def test_only_cards_inside_the_day_count() -> None:
    assert count(bar(-1, 0.5)) == 1   # closes at 00:00
    assert count(bar(23, 0.5)) == 0   # closes at 24:00
    assert count(bar(22, 0.5)) == 1


@pytest.mark.parametrize(("regime", "longs", "shorts"), [
    ("bear", 0, 1), ("neutral", 1, 1), ("bull", 1, 0),
])
def test_the_regime_gate_blocks_one_side(regime: str, longs: int, shorts: int) -> None:
    assert count(bar(1, 0.5), regime=regime) == longs
    assert count(bar(1, -0.5), regime=regime) == shorts


def test_a_strong_agreeing_pattern_gets_past_the_regime_gate() -> None:
    assert count(bar(1, 0.5, l2="LONG", conf=0.8), regime="bear") == 1
    assert count(bar(1, 0.5, l2="LONG", conf=0.79), regime="bear") == 0
    assert count(bar(1, 0.7, l2="SHORT", conf=0.9), regime="bear") == 0


def test_a_pair_counts_only_in_the_hours_live_scored_it() -> None:
    """It joined the fleet at 05:00: an earlier signal neither counts nor blocks."""
    rows = [bar(1, 0.5), bar(6, 0.5)]
    assert cards_1h(rows, {"BTC": {1}}, "neutral", 0, DAY) == 1
    assert cards_1h(rows, {"BTC": {6}}, "neutral", 0, DAY) == 1
    assert cards_1h(rows, {"BTC": set()}, "neutral", 0, DAY) == 0


def test_reads_the_hours_from_a_query_result() -> None:
    text = "run=48 completed success\nsymbol\tstring_agg\nBTC/USDT\t10,11\n1000PEPE/USDT\t7"
    assert read_scored(text) == {"BTC": {10, 11}, "1000PEPE": {7}}


def test_the_share_is_against_what_live_would_send_not_the_replay() -> None:
    """Live sends 0.83 of what the replay says: 100 replayed is 83 cards."""
    assert share_of_1h(83, 100) == pytest.approx(1.0)


@pytest.mark.parametrize(("cards", "replayed", "says"), [
    (40, 1, "CLEAR"),         # a quiet day can be any share
    (41, 1, "FIRED"),
    (60, 49, "CLEAR"),        # 1.48
    (60, 48, "FIRED"),        # 1.51
    (41, 0, "FIRED"),         # 1h would have sent nothing at all
])
def test_fires_only_above_both_40_cards_and_one_and_a_half_times(
    cards: int, replayed: int, says: str,
) -> None:
    assert verdict(cards, replayed).startswith(says)
