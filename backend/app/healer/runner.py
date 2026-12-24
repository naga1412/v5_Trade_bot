"""Healer detector runner — periodic loop over all C-series detectors.

Runs every 5 minutes (adequate cadence — detectors look at hourly / 2-h
lookbacks, so more frequent runs don't produce more signal). Heartbeats
per tick so the worker_watchdog can catch a stalled healer.

C5 (system_truth_detector.detect_system_truth) is the exception to the
"5-min lookback" norm above: it self-gates to run once per 24h and
diffs against yesterday's baseline, since it's a full field/layer/trap/
endpoint liveness sweep rather than a targeted anomaly check — see its
own module docstring.

The critical-severity finding from any detector fans out to
:func:`app.ops.alert_routing.alert_admin` at severity='critical' so the
operator's phone lights up. Non-critical findings are structured-log
only + persist to ``healer_findings`` for the healer-status probe.
"""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.healer.audit_run_detector import detect_audit_overdue
from app.healer.detectors import (
    c3_running_view,
    detect_blocked_rate_anomaly,
    detect_dispatch_error_rate,
    detect_per_symbol_prediction_freshness,
    detect_rl_checkpoint_load_health,
    detect_score_distribution_anomaly,
)
from app.healer.findings import HealerFinding, record_finding
from app.healer.mtf_health_detector import detect_mtf_health
from app.healer.regime_change_detector import detect_regime_change
from app.healer.system_truth_detector import detect_system_truth
from app.ops.alert_routing import alert_admin
from app.ops.heartbeat import record_heartbeat


log = logging.getLogger(__name__)


WORKER_NAME: str = "healer_detector_task"
HEALER_TICK_SECONDS: int = 5 * 60


# Detector menu — tuple of (name, coroutine). Adding a detector is
# one line here + one function in detectors.py.
Detector = Callable[
    [async_sessionmaker[AsyncSession]],
    Awaitable[list[HealerFinding]],
]

_DETECTORS: tuple[tuple[str, Detector], ...] = (
    ("C1_dispatch_error_rate", detect_dispatch_error_rate),
    ("C2_score_distribution_anomaly", detect_score_distribution_anomaly),
    ("C3_per_symbol_prediction_freshness",
     detect_per_symbol_prediction_freshness),
    ("C4_blocked_rate_anomaly", detect_blocked_rate_anomaly),
    # C5: self-gated to run once per 24h regardless of the 5-min tick
    # cadence (see system_truth_detector.SYSTEM_TRUTH_INTERVAL_HOURS) --
    # every other tick this returns [] near-instantly.
    ("C5_system_truth", detect_system_truth),
    # C6: DB is_active flag vs in-process loaded checkpoint divergence --
    # see detect_rl_checkpoint_load_health's docstring for the incident
    # this exists to make loud (10-day silent brain_decisions gap,
    # 2026-08-05 -> 2026-08-15).
    ("C6_rl_checkpoint_load_health", detect_rl_checkpoint_load_health),
    # C7: the MTF check losing its data, which otherwise looks like a quiet
    # market because a card that cannot be checked is withheld.
    ("C7_mtf_health", detect_mtf_health),
    # C8: the market regime has changed and stayed changed, so the score bar
    # was chosen for a market that is no longer here.
    ("C8_regime_change", detect_regime_change),
    # C9: no nightly audit has finished lately. The backend was killed partway
    # through it on six nights in December and nothing said so.
    ("C9_audit_overdue", detect_audit_overdue),
)


# Critical pages not yet delivered, tried again every tick: a page Telegram
# refused was otherwise gone, and the detector that raised it thinks it spoke.
_undelivered: deque[str] = deque(maxlen=20)

# Consecutive crashes per detector. A crashed detector is watching nothing, so
# it pages on the 2nd in a row, then every 6 hours (72 ticks).
_crashes: dict[str, int] = {}
_CRASH_REPEAT_TICKS: int = 72


def reset_for_tests() -> None:
    _undelivered.clear()
    _crashes.clear()


async def _deliver_pages() -> None:
    """Send what is waiting, oldest first.

    Two refusals and it stops until the next tick: one alone may be that page,
    but two is Telegram, and each try can cost a 10s timeout.
    """
    refused = 0
    for page in list(_undelivered):
        try:
            delivered = await alert_admin(page, level="critical")
        except Exception as e:  # noqa: BLE001
            log.warning("healer: alert_admin raised: %s", e)
            delivered = False
        if delivered:
            _undelivered.remove(page)
        else:
            refused += 1
            if refused == 2:
                return


def _crashed(label: str, error: Exception) -> list[HealerFinding]:
    """The finding for a detector that raised, when it is time to say so."""
    n = _crashes[label] = _crashes.get(label, 0) + 1
    if n < 2 or (n - 2) % _CRASH_REPEAT_TICKS:
        return []
    return [HealerFinding(
        "healer_crash", "critical",
        f"The {label} check has crashed {n} times in a row, so it is not "
        f"watching anything: {type(error).__name__}: {str(error)[:200]}",
        {"detector": label, "crashes": n},
    )]


async def run_one_tick(
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, int]:
    """One pass over every detector. Returns per-detector finding counts,
    -1 for a detector that crashed.

    Every finding is persisted via :func:`record_finding`. Critical
    findings additionally fan out to :func:`alert_admin` at
    severity='critical' — that's the Telegram-first path per the healer
    Phase 0 alerting policy.
    """
    counts: dict[str, int] = {}
    for label, detector in _DETECTORS:
        try:
            findings = await detector(session_factory)
        except Exception as e:  # noqa: BLE001
            # A broken detector must not kill the tick, or go unnoticed.
            log.exception("healer: detector %s raised: %s", label, e)
            findings = _crashed(label, e)
            counts[label] = -1
        else:
            _crashes.pop(label, None)
            counts[label] = len(findings)
        for f in findings:
            await record_finding(
                session_factory,
                detector_name=f.detector_name,
                severity=f.severity,
                summary=f.summary,
                details=f.details,
            )
            log.warning(
                "healer[%s] %s: %s", f.severity, f.detector_name, f.summary,
            )
            if f.severity == "critical":
                # Telegram refuses anything over 4,096 characters.
                _undelivered.append(
                    f"[HEALER] {f.detector_name}: {f.summary}"[:4000],
                )
    await _deliver_pages()
    return counts


async def run_healer_detector_loop(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    tick_seconds: float = HEALER_TICK_SECONDS,
    _sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Forever loop. Fires one detector tick, heartbeats, then sleeps."""
    log.info(
        "healer_detector_task: starting (tick=%.0fs, %d detectors)",
        tick_seconds, len(_DETECTORS),
    )
    while True:
        try:
            counts = await run_one_tick(session_factory)
            # "c3": C3's OWN view from this tick (lane, boot grace,
            # expected-pair count). The 15m lane read-back reads the
            # healer's lane from here -- the running process -- rather
            # than recomputing it in a fresh interpreter.
            await record_heartbeat(
                session_factory, WORKER_NAME,
                status="ok",
                details={"tick_counts": counts, "c3": c3_running_view()},
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.error("healer_detector_task: tick failed: %s", e)
            await record_heartbeat(
                session_factory, WORKER_NAME,
                status="error", details={"error": str(e)[:200]},
            )
        try:
            await _sleep(tick_seconds)
        except asyncio.CancelledError:
            raise


def start_healer_detector_task(
    session_factory: async_sessionmaker[AsyncSession],
) -> asyncio.Task[None]:
    """Spawn the detector loop. Wired from main:lifespan."""
    return asyncio.create_task(run_healer_detector_loop(
        session_factory=session_factory,
    ))


__all__ = [
    "HEALER_TICK_SECONDS",
    "WORKER_NAME",
    "run_healer_detector_loop",
    "run_one_tick",
    "start_healer_detector_task",
]
