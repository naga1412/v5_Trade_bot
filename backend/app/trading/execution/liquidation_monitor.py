"""SP-8 Phase J — liquidation monitor.

Spec sec 11.5 + sec 16. Polls every 30s for each open live_trade:

  1. Query Binance for current position state
  2. Compute buffer to liquidation = (current - liq) / (entry - liq)
  3. If buffer < 50% (default) OR < 5min predicted to liquidation:
     a. Telegram alert (urgent — overrides quiet hours)
     b. If buffer < 10%: auto-close via close_position() to prevent
        actual liquidation (saves the funding/fee penalty)

The auto-close-near-liquidation is more aggressive than spec sec 11.5
(which says alert-only). Operator request: when nobody's around to
react to the alert, closing at -90% loss beats a forced liquidation
at -100% + Binance's clawback fees.

Until 2026-12-12 it could not do any of this. It used Binance's
``entryPrice`` as the current price, and that never moves, so the buffer
was always 100%. It was started with no notifier, so a trip would only
have logged. And a check that failed was dropped while the heartbeat
said ok. Now the buffer is read off ``markPrice``, a page goes to
Telegram unless a notifier is given, and a position the monitor cannot
check pages too ("CANNOT PROTECT"), every ten minutes until it can.

DRILL: create DRILL_FILE in the running container. On its next tick the
loop walks a made-up LONG toward liquidation against an in-memory
exchange (nothing reaches Binance, nothing is written) and sends each
page through the real notifier, marked DRILL.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import httpx

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.exchanges.binance_live import (
    BinanceLiveClient,
    BinanceLiveError,
    OrderResult,
    PositionState,
)
from app.ops.heartbeat import record_heartbeat
from app.trading.kill_switches import (
    DEFAULTS as KILL_DEFAULTS,
    SwitchConfig,
    evaluate_liquidation_near,
)
# PR8 — write liquidation-buffer cooldown on auto-close
from app.db.live_cooldowns import upsert_cooldown
from app.db.live_exit_reasons import LiveExitReason
from app.trading.cooldown_compute import compute_cooldown_duration
from app.trading.pnl import compute_realized_pnl


log = logging.getLogger(__name__)


_POLL_INTERVAL_SECONDS = 30.0
_AUTO_CLOSE_BUFFER_PCT = 0.10  # 10% remaining buffer → auto-close
# A position the monitor cannot check pages at once, then again this often
# while it lasts. Only a clean check clears it.
_ERROR_REPEAT = timedelta(minutes=10)
DRILL_FILE = Path("/tmp/drill_liquidation")  # noqa: S108

Notify = Callable[[str], Awaitable[object]]


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _critical_page(message: str) -> bool:
    """Telegram, through the same routing the healer pages with."""
    from app.ops import alert_routing

    return await alert_routing.alert_admin(message, level="critical")


async def _page(notify: Notify | None, message: str) -> None:
    """Send, and say so in the log when it did not arrive."""
    if notify is None:
        return
    try:
        delivered = await notify(message)
    except Exception as e:  # noqa: BLE001
        log.error("liq monitor: page FAILED to send (%s): %s", e, message)
        return
    if delivered is False:
        log.error("liq monitor: page NOT delivered: %s", message)


@dataclass(frozen=True)
class OpenPosition:
    """The fields the monitor needs from one live_trades row."""

    trade_id: int
    user_id: int
    symbol: str            # canonical e.g. BTC/USDT
    direction: Literal["LONG", "SHORT"]
    entry_price: float
    stop_loss_price: float
    # PR8 — carried along so the auto-close path can stamp the cooldown
    # row with the trade's mtf_agreement (consulted later when the next
    # signal on this symbol fires; see app/trading/cooldown_compute.py).
    mtf_agreement: int | None = None
    # TIER 1 (defect sweep 2026-08-06): needed to compute pnl_usdt on close.
    position_value_usdt: float = 0.0


@dataclass(frozen=True)
class MonitorOutcome:
    trade_id: int
    symbol: str
    action: Literal["ok", "alert", "auto_closed", "error"]
    detail: str
    # TIER 1 (defect sweep 2026-08-06): the mark price used for the buffer
    # calc on auto_closed, so the DB write can compute pnl. None otherwise.
    exit_price: float | None = None


async def _list_open_positions(session: AsyncSession) -> list[OpenPosition]:
    # `status='open'` is the canonical predicate. `closed_at IS NULL`
    # alone would sweep up May-vintage legacy rows (id=7 WLD/USDT,
    # id=9 BTC/USDT) that are status='closed' AND closed_at NULL AND
    # exit_reason NULL — the monitor would poll Binance for symbols it
    # closed months ago and thrash on the stale entry_price.
    rows = (await session.execute(
        sa.text(
            "SELECT id, user_id, symbol, direction, entry_price, stop_loss, "
            "       mtf_agreement, position_value_usdt "
            "FROM live_trades WHERE status = 'open'"
        )
    )).all()
    return [
        OpenPosition(
            trade_id=r.id, user_id=r.user_id, symbol=r.symbol,
            direction=r.direction, entry_price=float(r.entry_price),
            stop_loss_price=float(r.stop_loss),
            mtf_agreement=getattr(r, "mtf_agreement", None),
            position_value_usdt=float(r.position_value_usdt),
        )
        for r in rows
    ]


async def _write_liquidation_buffer_close(
    session: AsyncSession,
    *,
    pos: OpenPosition,
    exit_price: float,
    settings,
    now: datetime,
) -> None:
    """PR8: stamp live_trades.exit_reason + upsert live_cooldowns.

    Called by run_liquidation_monitor_loop after evaluate_position
    reports action='auto_closed'. Keeps evaluate_position DB-agnostic
    so its unit tests can mock Binance only.

    The cooldown duration is whatever the operator configures for
    LIQUIDATION_BUFFER_BREACH (default 24h). Fail-open: if either write
    raises, the caller logs and the loop continues.

    TIER 1 (defect sweep 2026-08-06): pnl_usdt/pnl_pct were never written
    by any close path. ``exit_price`` is the mark price evaluate_position
    used for its buffer calculation — the real closing price for this
    auto-close, always known (unlike live_exit_monitor's EXTERNAL_CLOSE
    case), so pnl is always computable here.
    """
    pnl_pct, pnl_usdt = compute_realized_pnl(
        direction=pos.direction, entry_price=pos.entry_price,
        exit_price=exit_price, position_value_usdt=pos.position_value_usdt,
    )
    await session.execute(
        sa.text(
            "UPDATE live_trades SET "
            "  exit_reason = :reason, "
            "  exit_price = COALESCE(exit_price, :px), "
            "  pnl_pct = COALESCE(pnl_pct, :pnl_pct), "
            "  pnl_usdt = COALESCE(pnl_usdt, :pnl_usdt), "
            "  closed_at = COALESCE(closed_at, :ts) "
            "WHERE id = :id"
        ),
        {
            "reason": LiveExitReason.LIQUIDATION_BUFFER_BREACH.value,
            "px": exit_price,
            "pnl_pct": pnl_pct,
            "pnl_usdt": pnl_usdt,
            "ts": now,
            "id": pos.trade_id,
        },
    )
    duration = compute_cooldown_duration(
        LiveExitReason.LIQUIDATION_BUFFER_BREACH.value, settings,
    )
    if duration > timedelta(0):
        await upsert_cooldown(
            session,
            user_id=pos.user_id,
            symbol=pos.symbol,
            cooldown_until=now + duration,
            last_exit_reason=LiveExitReason.LIQUIDATION_BUFFER_BREACH.value,
            last_mtf_agreement=pos.mtf_agreement,
        )


def _binance_native(symbol: str) -> str:
    return symbol.replace("/", "")


async def evaluate_position(
    *,
    pos: OpenPosition,
    binance: BinanceLiveClient,
    notify: Notify | None = None,
) -> MonitorOutcome:
    """Check one position's distance to liquidation; act if dangerous.

    Returns the outcome. The caller is responsible for marking the
    closed_at + writing the tax_event row when action == 'auto_closed'.
    """
    try:
        live_pos = await binance.get_position(symbol=_binance_native(pos.symbol))
    except BinanceLiveError as e:
        return MonitorOutcome(
            trade_id=pos.trade_id, symbol=pos.symbol, action="error",
            detail=f"get_position failed: {e}",
        )

    if live_pos is None:
        # Binance reports the position as already closed. Caller should
        # reconcile (mark our row closed_at, write tax_event).
        return MonitorOutcome(
            trade_id=pos.trade_id, symbol=pos.symbol, action="ok",
            detail="position no longer open on Binance (closed externally?)",
        )

    mark = live_pos.mark_price
    if mark is None or mark <= 0:
        return MonitorOutcome(
            trade_id=pos.trade_id, symbol=pos.symbol, action="error",
            detail="Binance sent no mark price, so the distance to "
                   "liquidation cannot be read",
        )

    cfg = SwitchConfig(
        name="liquidation_near", enabled=True,
        threshold_value=KILL_DEFAULTS["liquidation_near"],
    )
    decision = evaluate_liquidation_near(
        current_price=mark,
        liquidation_price=live_pos.liquidation_price,
        entry_price=pos.entry_price,
        cfg=cfg,
    )

    if not decision.tripped:
        return MonitorOutcome(
            trade_id=pos.trade_id, symbol=pos.symbol, action="ok",
            detail=f"buffer healthy (mark=${mark:.2f}, liq=${live_pos.liquidation_price:.2f})",
        )

    initial_distance = abs(pos.entry_price - live_pos.liquidation_price)
    current_distance = abs(mark - live_pos.liquidation_price)
    buffer = (current_distance / initial_distance) if initial_distance > 0 else 0.0

    if buffer < _AUTO_CLOSE_BUFFER_PCT:
        # Auto-close to prevent forced liquidation.
        try:
            fill = await binance.close_position(symbol=_binance_native(pos.symbol))
        except BinanceLiveError as e:
            return MonitorOutcome(
                trade_id=pos.trade_id, symbol=pos.symbol, action="error",
                detail=f"auto-close failed at buffer {buffer:.1%}: {e}",
            )
        msg = (
            f"AUTO-CLOSED {pos.symbol} (buffer {buffer:.1%} < "
            f"{_AUTO_CLOSE_BUFFER_PCT:.0%}; preventing liquidation)"
        )
        log.warning(msg)
        await _page(notify, f"🔥 {msg}")
        return MonitorOutcome(
            trade_id=pos.trade_id, symbol=pos.symbol, action="auto_closed",
            detail=msg,
            # The close's own fill; the mark if Binance did not report one.
            exit_price=fill.avg_fill_price if fill.avg_fill_price > 0 else mark,
        )

    # Buffer in the warning zone: alert but don't close.
    msg = (
        f"liq-near {pos.symbol}: {decision.reason}. "
        f"buffer {buffer:.1%}; will auto-close at {_AUTO_CLOSE_BUFFER_PCT:.0%}"
    )
    log.warning(msg)
    await _page(notify, f"⚠️ {msg}")
    return MonitorOutcome(
        trade_id=pos.trade_id, symbol=pos.symbol, action="alert", detail=msg,
    )


# trade_id -> when it last paged that the position could not be checked.
_error_paged: dict[int, datetime] = {}


async def _report_error(notify: Notify | None, outcome: MonitorOutcome) -> None:
    """A check that failed is not a healthy position. Say so, loudly."""
    log.error(
        "liq monitor: CANNOT PROTECT %s (trade %d): %s",
        outcome.symbol, outcome.trade_id, outcome.detail,
    )
    now = _now()
    last = _error_paged.get(outcome.trade_id)
    if last is not None and now - last < _ERROR_REPEAT:
        return
    _error_paged[outcome.trade_id] = now
    await _page(
        notify,
        f"🚨 LIQUIDATION MONITOR CANNOT PROTECT {outcome.symbol} "
        f"(trade {outcome.trade_id}): {outcome.detail}. "
        f"Check the position on Binance by hand.",
    )


@dataclass(frozen=True)
class DrillStep:
    mark: float
    buffer: float
    outcome: MonitorOutcome


class _DrillExchange(BinanceLiveClient):
    """An exchange that exists only in memory. Its HTTP client refuses
    every request, so nothing in a drill can reach Binance."""

    def __init__(self) -> None:
        super().__init__(
            api_key="drill", api_secret="drill",
            http=httpx.AsyncClient(transport=httpx.MockTransport(
                lambda req: httpx.Response(599, text="drill: no network"),
            )),
        )
        self.state: PositionState | None = None
        self.close_fails = False

    async def get_position(self, *, symbol: str) -> PositionState | None:
        return self.state

    async def close_position(self, *, symbol: str) -> OrderResult:
        if self.close_fails:
            raise BinanceLiveError("drill: the exchange refused the close")
        assert self.state is not None
        return OrderResult(
            binance_order_id="drill", symbol=symbol, side="SELL",
            qty=abs(self.state.position_amt),
            avg_fill_price=float(self.state.mark_price or 0),
            status="FILLED", raw={},
        )


# (mark price, whether the close fails); entry 80,000, liquidation 72,000.
_DRILL_ENTRY, _DRILL_LIQ = 80_000.0, 72_000.0
_DRILL_PATH: tuple[tuple[float, bool], ...] = (
    (79_000.0, False),  # 87.5%: healthy
    (75_000.0, False),  # 37.5%: alert
    (72_400.0, False),  # 5.0%: auto-close
    (72_400.0, True),   # 5.0%, and the close is refused: CANNOT PROTECT
)


async def run_drill(notify: Notify | None) -> list[DrillStep]:
    """Walk a made-up LONG to liquidation through the real evaluate_position
    and the real pager. Each page is marked DRILL."""
    async def drill_notify(message: str) -> object:
        return await notify(f"DRILL. {message}") if notify is not None else None

    pos = OpenPosition(
        trade_id=-1, user_id=0, symbol="DRILL/USDT", direction="LONG",
        entry_price=_DRILL_ENTRY, stop_loss_price=_DRILL_ENTRY * 0.98,
    )
    exchange = _DrillExchange()
    steps: list[DrillStep] = []
    try:
        for mark, close_fails in _DRILL_PATH:
            exchange.state = PositionState(
                symbol="DRILLUSDT", position_amt=0.01, entry_price=_DRILL_ENTRY,
                leverage=10, liquidation_price=_DRILL_LIQ, unrealized_pnl=0.0,
                mark_price=mark,
            )
            exchange.close_fails = close_fails
            outcome = await evaluate_position(
                pos=pos, binance=exchange, notify=drill_notify,
            )
            if outcome.action == "error":
                await _report_error(drill_notify, outcome)
            buffer = abs(mark - _DRILL_LIQ) / abs(_DRILL_ENTRY - _DRILL_LIQ)
            steps.append(DrillStep(mark=mark, buffer=buffer, outcome=outcome))
            log.warning(
                "liq monitor DRILL step %d: mark=%.0f buffer=%.1f%% -> %s",
                len(steps), mark, buffer * 100, outcome.action,
            )
    finally:
        _error_paged.pop(pos.trade_id, None)
        await exchange.aclose()
    return steps


async def run_liquidation_monitor_loop(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    binance_factory: Callable[[], BinanceLiveClient],
    notify: Notify | None = None,
    poll_interval_s: float = _POLL_INTERVAL_SECONDS,
    _sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Forever-loop. Each tick: poll all open live_trades + evaluate.

    binance_factory: Phase J wires this to build a fresh client per
    iteration using the vault-decrypted keys. Per-call construction
    avoids stale clients after key rotation.

    notify: defaults to a critical Telegram page. main.py never passed one,
    so until 2026-12-12 a trip could only reach the log.
    """
    if notify is None:
        notify = _critical_page
    log.info(
        "liq monitor: starting (poll_interval=%.1fs)", poll_interval_s,
    )
    while True:
        try:
            await _sleep(poll_interval_s)
        except asyncio.CancelledError:
            raise

        if DRILL_FILE.exists():
            DRILL_FILE.unlink(missing_ok=True)
            try:
                await run_drill(notify)
            except Exception as e:  # noqa: BLE001
                log.error("liq monitor DRILL FAILED: %s", e)

        try:
            async with session_factory() as session:
                positions = await _list_open_positions(session)
            if not positions:
                # Heartbeat-via-log so the watchdog has a signal even when
                # there are zero open live trades (the steady state in
                # Manual mode). Capped to once per minute to keep volume
                # reasonable.
                log.info("liq monitor: tick (no open positions)")
                # FU-1: record heartbeat in steady-state too.
                await record_heartbeat(
                    session_factory, "liquidation_monitor_task",
                    status="ok", details={"open_positions": 0},
                )
                continue

            errors: list[str] = []
            client = binance_factory()
            try:
                # PR8: settings consulted only on auto-close path; lazy
                # import keeps the dispatcher → settings → import graph
                # tidy.
                from app.config import get_settings as _get_pr8_settings
                pr8_settings = _get_pr8_settings()
                for pos in positions:
                    try:
                        outcome = await evaluate_position(
                            pos=pos, binance=client, notify=notify,
                        )
                    except Exception as e:  # noqa: BLE001
                        outcome = MonitorOutcome(
                            trade_id=pos.trade_id, symbol=pos.symbol,
                            action="error", detail=f"the check raised: {e}",
                        )
                    if outcome.action == "error":
                        errors.append(f"{pos.symbol} #{pos.trade_id}: {outcome.detail}"[:200])
                        await _report_error(notify, outcome)
                        continue
                    _error_paged.pop(pos.trade_id, None)
                    # PR8: when auto-close fires, stamp the cooldown
                    # state. We open a fresh session for the writes
                    # because `session` above was closed; reusing it
                    # would raise InvalidStateError. Failure here
                    # logs + continues — the position IS closed on
                    # Binance regardless.
                    if outcome.action == "auto_closed":
                        try:
                            # TIER 1 (defect sweep 2026-08-06): evaluate_
                            # position always sets exit_price when it
                            # returns "auto_closed" — this is a genuine
                            # invariant check, not defensive noise, so
                            # pnl can never silently go unset here.
                            assert outcome.exit_price is not None, (
                                "auto_closed outcome missing exit_price"
                            )
                            async with session_factory() as wsession:
                                await _write_liquidation_buffer_close(
                                    wsession, pos=pos,
                                    exit_price=outcome.exit_price,
                                    settings=pr8_settings,
                                    now=_now(),
                                )
                                await wsession.commit()
                        except Exception as e:  # noqa: BLE001
                            log.error(
                                "liq monitor: liquidation-buffer "
                                "exit_reason/cooldown write failed "
                                "for trade_id=%d: %s",
                                pos.trade_id, e,
                            )
            finally:
                await client.aclose()
            # A position that could not be checked is not "ok".
            await record_heartbeat(
                session_factory, "liquidation_monitor_task",
                status="error" if errors else "ok",
                details={"open_positions": len(positions), "errors": errors[:5]},
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.error("liq monitor iteration failed: %s", e)
            await _page(notify, f"🚨 LIQUIDATION MONITOR FAILED its check: {e}")
            await record_heartbeat(
                session_factory, "liquidation_monitor_task",
                status="error", details={"error": str(e)[:200]},
            )


def start_liquidation_monitor(
    session_factory: async_sessionmaker[AsyncSession],
    binance_factory: Callable[[], BinanceLiveClient],
    *,
    notify: Notify | None = None,
) -> asyncio.Task[None]:
    return asyncio.create_task(run_liquidation_monitor_loop(
        session_factory=session_factory,
        binance_factory=binance_factory, notify=notify,
    ))


__all__ = [
    "DRILL_FILE",
    "MonitorOutcome",
    "OpenPosition",
    "evaluate_position",
    "run_drill",
    "run_liquidation_monitor_loop",
    "start_liquidation_monitor",
]
