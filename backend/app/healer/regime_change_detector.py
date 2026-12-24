"""Healer detector C8 -- the regime gate has changed state and stayed changed.

In a bear market the gate blocks most LONGs, and the score bar was chosen with
that in force. When it lifts, the same bar sends about twice the cards. On
2026-12-11 the operator chose to be alerted and decide again, rather than have
the bar move by itself.

SUSTAIN is 48 hours, which is three daily reads, because one read flaps. Over
3,154 days of BTC history the regime left bear 144 times, and went back on the
next read in 31 of them. Back in bear within a week:

    after 1 read 48%, after 2 reads 36%, after 3 reads 24%, after 4 reads 16%

A change in any direction counts, not just leaving bear: each one changes which
side is blocked. That is about 10 pages a year.

State lives in healer_findings, so it survives a deploy: an `info` row for each
change of regime, a `critical` row for each page. Deciding "changed from what"
uses the last page, or bear when there has been none, because bear is what the
current bar was chosen under.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.core.regime.market_regime import get_cached_market_regime
from app.healer import lane_card_volume as volume
from app.healer.findings import HealerFinding

READ_NAME: str = "market_regime"
PAGE_NAME: str = "regime_change"

SUSTAIN = timedelta(hours=48)
REMIND_EVERY = timedelta(hours=24)
MAX_PAGES: int = 3
BASELINE_REGIME: str = "bear"

_BLOCKED = {"bear": "LONG", "bull": "SHORT"}


async def _history(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[list[tuple[datetime, dict]], list[tuple[datetime, dict]]]:
    """(regime changes, pages), oldest first."""
    async with session_factory() as session:
        rows = (await session.execute(
            sa.text(
                "SELECT detector_name, detected_at, details FROM healer_findings "
                "WHERE detector_name IN (:r, :p) ORDER BY id DESC LIMIT 100"
            ),
            {"r": READ_NAME, "p": PAGE_NAME},
        )).all()
    reads: list[tuple[datetime, dict]] = []
    pages: list[tuple[datetime, dict]] = []
    for name, at, details in reversed(rows):
        if isinstance(at, str):
            at = datetime.fromisoformat(at)
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if isinstance(details, str):
            details = json.loads(details)
        (reads if name == READ_NAME else pages).append((at, details))
    return reads, pages


def _away_since(
    reads: list[tuple[datetime, dict]], told: str,
) -> datetime | None:
    """When the market was last seen to leave *told*; None if it is there now."""
    since = None
    for at, d in reads:
        if d["regime"] == told:
            since = None
        elif since is None:
            since = at
    return since


def _bar(s: Any) -> float | None:
    """The score bar, when there is one bar and it is the lane we measured."""
    if s.LIVE_LANE_TIMEFRAME != "15m":
        return None
    if s.MIN_ENTRY_SCORE_LONG != s.MIN_ENTRY_SCORE_SHORT:
        return None
    return s.MIN_ENTRY_SCORE_LONG


def _bars(s: Any) -> list:
    return [s.LIVE_LANE_TIMEFRAME, s.MIN_ENTRY_SCORE_LONG, s.MIN_ENTRY_SCORE_SHORT]


def _message(told: str, regime: str, days: int, s: Any) -> str:
    effect = []
    if told in _BLOCKED:
        effect.append(f"{_BLOCKED[told]} cards are no longer blocked.")
    if regime in _BLOCKED:
        effect.append(f"Most {_BLOCKED[regime]} cards are now blocked.")

    bar = _bar(s)
    cards = None if bar is None else volume.expected_cards(regime, bar)
    if bar is None or cards is None:
        numbers = "There is no estimate of the new card count at the current settings."
    else:
        numbers = f"At your bar of {bar:.2f}, expect about {cards:.0f} cards a weekday."
        best = volume.bar_for(regime)
        if best is None:
            numbers += " No bar that was measured gives about 25."
        elif best == round(bar, 2):
            numbers += " That is already the bar closest to 25."
        else:
            numbers += (
                f" A bar of {best:.2f} would give about "
                f"{volume.expected_cards(regime, best):.0f}."
            )
    return (
        f"The market is now {regime}: it has been out of {told} for {days} days. "
        f"{' '.join(effect)} {numbers} Nothing changes until you change it."
    )


async def detect_regime_change(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
) -> list[HealerFinding]:
    s = get_settings()
    if not s.REGIME_GATE_ENABLED:
        return []
    regime = await get_cached_market_regime()
    if regime is None:
        return []
    now = now or datetime.now(timezone.utc)
    reads, pages = await _history(session_factory)

    found: list[HealerFinding] = []
    if not reads or reads[-1][1]["regime"] != regime:
        found.append(HealerFinding(
            READ_NAME, "info", f"market regime is {regime}", {"regime": regime},
        ))
        reads.append((now, {"regime": regime}))

    told, page = BASELINE_REGIME, 1
    if pages:
        last_at, last = pages[-1]
        told = last["regime"]
        if (
            regime == told
            and last["page"] < MAX_PAGES
            and now - last_at >= REMIND_EVERY
            and last["bars"] == _bars(s)  # else a bar moved: they have decided
        ):
            told, page = last["came_from"], last["page"] + 1

    since = _away_since(reads, told)
    if since is None or now - since < SUSTAIN:
        return found

    found.append(HealerFinding(
        PAGE_NAME, "critical", _message(told, regime, (now - since).days, s),
        {"regime": regime, "came_from": told, "page": page, "bars": _bars(s)},
    ))
    return found


__all__ = ["SUSTAIN", "detect_regime_change"]
