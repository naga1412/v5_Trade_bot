"""How many cards a weekday the 15m lane sends, by market regime and score bar.

Used only to tell the operator what a bar would give; nothing here moves a bar.

Measured by replaying production's scoring on every pair-hour the live lane
scored, 19 September to 10 December 2026, with today's gates: 12 bear weekdays,
33 neutral, 14 bull. Scaled by 0.88, what live sends of what the replay says
(0.75 for pairs outside the 42 that figure was measured on). Calibrating each
regime and side separately instead moves no figure at 0.48 by more than 3.

The regime is a first-order driver of the bar, not a correction to it. Bear at
0.48 and neutral at 0.52 send about the same, so a 0.04 move in the bar absorbs
a whole regime change; moving the lane from 1h to 15m took 0.12. Deciding the
bar again starts from there.

One weekday varies widely around these: at 0.48, from 8 to 49 in bear, 21 to 73
in neutral, 10 to 71 in bull.
"""
from __future__ import annotations

TARGET: float = 25.0

# 15m, the same bar for LONG and SHORT.
CARDS_PER_WEEKDAY: dict[str, dict[float, float]] = {
    "bear": {
        0.40: 45.9, 0.41: 44.5, 0.42: 40.9, 0.43: 37.8, 0.44: 35.2, 0.45: 31.5,
        0.46: 28.7, 0.47: 25.8, 0.48: 21.3, 0.49: 18.7, 0.50: 16.1, 0.51: 14.0,
        0.52: 11.8, 0.53: 10.0, 0.54: 8.2, 0.55: 6.5, 0.56: 4.8,
    },
    "neutral": {
        0.40: 83.5, 0.41: 78.9, 0.42: 74.7, 0.43: 69.9, 0.44: 64.9, 0.45: 60.0,
        0.46: 54.8, 0.47: 49.7, 0.48: 44.4, 0.49: 38.8, 0.50: 33.8, 0.51: 28.9,
        0.52: 24.5, 0.53: 20.6, 0.54: 17.1, 0.55: 13.3, 0.56: 10.2,
    },
    "bull": {
        0.40: 64.9, 0.41: 61.8, 0.42: 58.4, 0.43: 54.6, 0.44: 51.4, 0.45: 48.0,
        0.46: 45.2, 0.47: 41.3, 0.48: 37.4, 0.49: 34.7, 0.50: 30.4, 0.51: 26.8,
        0.52: 22.7, 0.53: 19.5, 0.54: 16.7, 0.55: 13.0, 0.56: 10.1,
    },
}

# A bar this far off TARGET is not "about 25".
_NEAR = 5.0


def expected_cards(regime: str, bar: float) -> float | None:
    return CARDS_PER_WEEKDAY[regime].get(round(bar, 2))


def bar_for(regime: str) -> float | None:
    """The bar that comes closest to TARGET, or None if none comes near."""
    table = CARDS_PER_WEEKDAY[regime]
    best = min(table, key=lambda b: abs(table[b] - TARGET), default=None)
    if best is None or abs(table[best] - TARGET) > _NEAR:
        return None
    return best


__all__ = ["CARDS_PER_WEEKDAY", "TARGET", "bar_for", "expected_cards"]
