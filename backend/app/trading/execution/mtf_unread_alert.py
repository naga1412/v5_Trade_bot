"""Tell the operator when a card is withheld because MTF data is missing.

A withheld card looks exactly like no signal, so without this an MTF outage
under `MTF_UNREAD_BLOCKS` would be a silent trading halt.

One Telegram message an hour at most, counting the cards it stands for: one
outage withholds a card from every symbol that had one.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from app.ops.alert_routing import alert_admin

log = logging.getLogger(__name__)

_ALERT_EVERY = timedelta(hours=1)

_last_alert: datetime | None = None
_unreported = 0


async def report_unsent_card(
    symbol: str, direction: str, detail: str, *, now: datetime | None = None,
) -> None:
    """Count one withheld card; alert if none has gone out for an hour.

    Never raises: it runs inside the live candle loop.
    """
    global _last_alert, _unreported
    n = now or datetime.now(timezone.utc)
    _unreported += 1
    if _last_alert is not None and n - _last_alert < _ALERT_EVERY:
        return
    # Claimed before the await, so a fleet withheld at one close is one alert.
    previous, _last_alert = _last_alert, n
    count, _unreported = _unreported, 0
    try:
        delivered = await alert_admin(
            f"{count} card{'s' if count > 1 else ''} not sent: the multi-"
            f"timeframe check could not read its data. Latest: {symbol} "
            f"{direction} -- {detail}. The bot tries again on every new bar.",
            level="critical",
        )
    except Exception as exc:  # noqa: BLE001
        log.error("mtf_unread_alert failed: %s", exc)
        delivered = False
    if not delivered:
        _last_alert = previous
        _unreported += count


def reset_for_tests() -> None:
    global _last_alert, _unreported
    _last_alert, _unreported = None, 0
