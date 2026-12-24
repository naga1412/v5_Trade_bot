"""Healer Phase 0 detectors — pure-logic tests against an in-memory SQLite.

The detectors are ``async`` functions taking a session factory; each test
here sets up a per-detector schema fixture, seeds the exact row shape
that should (or should not) trigger the detector, and asserts on the
returned :class:`HealerFinding` list.

Not covered here (belongs to the runner tests): finding persistence,
alert_admin fan-out, worker heartbeats. Those are integration-shaped.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import get_settings
from app.healer import detectors as detectors_mod
from app.healer.detectors import (
    detect_blocked_rate_anomaly,
    detect_dispatch_error_rate,
    detect_per_symbol_prediction_freshness,
    detect_rl_checkpoint_load_health,
    detect_score_distribution_anomaly,
)
from app.healer.findings import DISPATCH_EXCEPTION_DETECTOR
from app.rl.checkpoints import (
    ActiveRlCheckpoint,
    clear_active,
    get_active_policy_and_checkpoint,
    set_active,
)


@pytest.fixture(autouse=True)
def _settings_cache_never_leaks():
    """A lane flipped in one test must not survive into the next.

    get_settings() is lru-cached. This fixture is autouse and requests
    nothing, so it tears down AFTER monkeypatch has restored the env; the
    cache is cleared then, and the next read sees the restored env.
    """
    yield
    get_settings.cache_clear()


def _set_lane(monkeypatch: pytest.MonkeyPatch, tf: str) -> None:
    """Flip the lane the way the OPERATOR does: the env var, through Settings.

    Not a patch of any module attribute. C3 must follow
    LIVE_LANE_TIMEFRAME itself, so the tests drive that and nothing
    downstream of it.
    """
    monkeypatch.setenv("LIVE_LANE_TIMEFRAME", tf)
    get_settings.cache_clear()


@pytest.fixture
def bypass_c3_boot_grace(monkeypatch):
    """Force C3 to skip the boot-grace check so tests can exercise the
    detector body without waiting real wall-clock time. The Phase 0
    completion adds a 1h+5min grace at module load; tests need to opt in."""
    monkeypatch.setattr(
        detectors_mod, "_container_uptime_seconds", lambda: 999_999.0,
    )


@pytest.fixture(autouse=True)
def _reset_c3_universe_stall_streak():
    """Wipe the in-memory C3 universe-stall streak between tests so a
    prior test's streak can't cascade into an unrelated test's assertion."""
    detectors_mod._C3_UNIVERSE_STALL_STREAK.clear()
    yield
    detectors_mod._C3_UNIVERSE_STALL_STREAK.clear()


@pytest.fixture(autouse=True)
def _reset_c3_per_symbol_drop_dedup():
    """Wipe the in-memory per-symbol-drop dedup state between tests."""
    detectors_mod._C3_LAST_PER_SYMBOL_DROP.clear()
    yield
    detectors_mod._C3_LAST_PER_SYMBOL_DROP.clear()


@pytest.fixture(autouse=True)
def _reset_rl_checkpoint_module_state():
    """Wipe app.rl.checkpoints' module-scope active-pair state between
    tests so C6 tests don't leak into each other or into unrelated
    detector tests that happen to run in the same session."""
    clear_active()
    yield
    clear_active()


# ---- fixtures -----------------------------------------------------------


async def _mk_healer_findings_engine():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        # SQLite stand-in for healer_findings — no JSONB, but the
        # detector's ``details->>'exception_type'`` idiom is exercised
        # via a JSON1 workaround in the query. To keep the test suite
        # dialect-portable we use TEXT for details + query
        # json_extract to peek at the exception_type.
        await conn.execute(sa.text(
            "CREATE TABLE healer_findings ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "detector_name TEXT NOT NULL, "
            "detected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "severity TEXT NOT NULL, "
            "summary TEXT NOT NULL, "
            "details TEXT)"
        ))
        await conn.execute(sa.text(
            "CREATE TABLE healer_known_error_types ("
            "error_type TEXT PRIMARY KEY, "
            "first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "seen_count INTEGER NOT NULL DEFAULT 1)"
        ))
    return engine


async def _mk_predictions_engine(
    *,
    seed_universe: list[str] | None = None,
    fleet_symbols: list[str] | None = None,
    fleet_snapshot_age: timedelta = timedelta(0),
    prev_fleet_symbols: list[str] | None = None,
    prev_snapshot_age: timedelta = timedelta(hours=7),
):
    """SQLite in-memory fixture for C3 tests.

    ``seed_universe`` (Binance no-slash form, e.g. ``["BTCUSDT",
    "ETHUSDT"]``) seeds one row per symbol in asset_universe with
    snapshot_at=NOW. C3 requires a non-empty current universe now
    (universe-scope fix 2026-07-24); pass an explicit list unless the
    test is exercising the empty-universe guard.

    Note: for tests that seed predictions with slash-form symbols like
    'SYM0/USDT', pass the corresponding no-slash forms 'SYM0USDT' here.

    ``live_fleet_universe`` IS SEEDED TOO (2026-12-06), because that is
    what C3 now reads -- the same table the keepalive and futures_poll
    fleets select from. ``fleet_symbols`` defaults to ``seed_universe``
    so every existing test keeps its meaning; pass it explicitly to make
    the fleet DIFFER from asset_universe, which is the whole point of the
    population tests below. ``fleet_snapshot_age`` dates the latest
    snapshot; ``prev_fleet_symbols`` seeds a previous one, so the
    new-symbol grace on never-reported pairs can be exercised.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(sa.text(
            "CREATE TABLE predictions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "symbol TEXT NOT NULL, "
            "timeframe TEXT NOT NULL, "
            "ts TEXT NOT NULL, "
            "direction TEXT NOT NULL, "
            "final_score REAL NOT NULL, "
            "confidence REAL NOT NULL)"
        ))
        # worker_heartbeats — needed by C3's _shadow_worker_is_fresh
        # helper to decide universe-stall vs per-symbol-drop.
        await conn.execute(sa.text(
            "CREATE TABLE worker_heartbeats ("
            "worker_name TEXT PRIMARY KEY, "
            "beat_at TEXT NOT NULL, "
            "last_status TEXT, "
            "details TEXT)"
        ))
        # asset_universe — needed by C3's universe-scope filter (added
        # 2026-07-24). Same column names as prod's SP-3.5 schema.
        await conn.execute(sa.text(
            "CREATE TABLE asset_universe ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "symbol TEXT NOT NULL, "
            "snapshot_at TEXT NOT NULL, "
            "quote_volume_usd_24h REAL, "
            "rank INTEGER)"
        ))
        if seed_universe:
            now_iso = datetime.now(timezone.utc).isoformat()
            for i, sym in enumerate(seed_universe):
                await conn.execute(sa.text(
                    "INSERT INTO asset_universe "
                    "(symbol, snapshot_at, quote_volume_usd_24h, rank) "
                    "VALUES (:s, :t, 0, :r)"
                ), {"s": sym, "t": now_iso, "r": i})
        # live_fleet_universe -- prod's columns (verified 2026-12-06:
        # symbol, cohort, qvol_24h, spread_bps, depth_0_5pct_usdt,
        # snapshot_at).
        await conn.execute(sa.text(
            "CREATE TABLE live_fleet_universe ("
            "symbol TEXT NOT NULL, cohort TEXT NOT NULL, "
            "qvol_24h REAL, spread_bps REAL, depth_0_5pct_usdt REAL, "
            "snapshot_at TEXT NOT NULL)"
        ))
        fleet = fleet_symbols if fleet_symbols is not None else seed_universe
        now = datetime.now(timezone.utc)
        snaps = []
        if prev_fleet_symbols is not None:
            snaps.append((prev_fleet_symbols, now - prev_snapshot_age))
        if fleet:
            snaps.append((fleet, now - fleet_snapshot_age))
        for members, at in snaps:
            for sym in members:
                await conn.execute(sa.text(
                    "INSERT INTO live_fleet_universe "
                    "(symbol, cohort, qvol_24h, spread_bps, depth_0_5pct_usdt, snapshot_at) "
                    "VALUES (:s, 'established_top20', 0, 0, 0, :t)"
                ), {"s": sym, "t": at.isoformat()})
    return engine


async def _mk_telegram_signals_engine():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(sa.text(
            "CREATE TABLE telegram_signals ("
            "id TEXT PRIMARY KEY, "
            "sent_at TEXT NOT NULL, "
            "response TEXT)"
        ))
    return engine


async def _mk_rl_checkpoints_engine():
    """SQLite mirror of migration 0015's rl_checkpoints table (C6 tests)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(sa.text(
            "CREATE TABLE rl_checkpoints ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "model_name TEXT NOT NULL, "
            "version TEXT NOT NULL, "
            "checkpoint_uri TEXT NOT NULL, "
            "sha256 TEXT NOT NULL, "
            "trained_at TEXT NOT NULL, "
            "train_data_window TEXT NOT NULL, "
            "eval_results TEXT NOT NULL, "
            "is_active INTEGER NOT NULL DEFAULT 0, "
            "activated_at TEXT, "
            "deactivated_at TEXT, "
            "notes TEXT)"
        ))
    return engine


async def _insert_rl_checkpoint(
    engine, *, id_: int, model_name: str = "ppo_policy_v1",
    version: str = "v1", is_active: bool = True,
) -> None:
    async with engine.begin() as conn:
        await conn.execute(sa.text(
            "INSERT INTO rl_checkpoints "
            "(id, model_name, version, checkpoint_uri, sha256, trained_at, "
            " train_data_window, eval_results, is_active) "
            "VALUES (:id, :mn, :v, 'file:///tmp/x.pt', :sha, "
            " '2026-08-01', '30d', '{}', :active)"
        ), {
            "id": id_, "mn": model_name, "v": version,
            "sha": "0" * 64, "active": int(is_active),
        })


# ---- C1 tests -----------------------------------------------------------


@pytest.mark.asyncio
async def test_c1_novel_exception_type_alarms_critical() -> None:
    """First time an exception_type appears → critical alarm."""
    engine = await _mk_healer_findings_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        await s.execute(sa.text(
            "INSERT INTO healer_findings "
            "(detector_name, detected_at, severity, summary, details) "
            "VALUES (:d, :t, 'warning', 'x', :j)"
        ), {
            "d": DISPATCH_EXCEPTION_DETECTOR,
            "t": (now - timedelta(minutes=5)).isoformat(),
            "j": json.dumps({"exception_type": "AsyncpgDataError"}),
        })
        await s.commit()

    findings = await detect_dispatch_error_rate(factory)
    assert len(findings) == 1
    assert findings[0].severity == "critical"
    assert "NEVER-BEFORE-SEEN" in findings[0].summary
    assert findings[0].details is not None
    assert findings[0].details["exception_type"] == "AsyncpgDataError"


@pytest.mark.asyncio
async def test_c1_known_type_below_rate_limit_no_finding() -> None:
    """Known type + <=5 hits → no finding."""
    engine = await _mk_healer_findings_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        await s.execute(sa.text(
            "INSERT INTO healer_known_error_types "
            "(error_type, first_seen_at, last_seen_at, seen_count) "
            "VALUES ('BinanceLiveError', '2026-07-01', '2026-07-01', 42)"
        ))
        await s.commit()
    now = datetime.now(timezone.utc)
    async with factory() as s:
        for _ in range(3):
            await s.execute(sa.text(
                "INSERT INTO healer_findings "
                "(detector_name, detected_at, severity, summary, details) "
                "VALUES (:d, :t, 'warning', 'x', :j)"
            ), {
                "d": DISPATCH_EXCEPTION_DETECTOR,
                "t": (now - timedelta(minutes=5)).isoformat(),
                "j": json.dumps({"exception_type": "BinanceLiveError"}),
            })
        await s.commit()

    findings = await detect_dispatch_error_rate(factory)
    assert findings == []


@pytest.mark.asyncio
async def test_c1_known_type_above_rate_limit_alarms_warning() -> None:
    """Known type + >5 hits/hr → warning alarm."""
    engine = await _mk_healer_findings_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        await s.execute(sa.text(
            "INSERT INTO healer_known_error_types "
            "(error_type, first_seen_at, last_seen_at, seen_count) "
            "VALUES ('BinanceLiveError', '2026-07-01', '2026-07-01', 42)"
        ))
        await s.commit()
    now = datetime.now(timezone.utc)
    async with factory() as s:
        for _ in range(7):
            await s.execute(sa.text(
                "INSERT INTO healer_findings "
                "(detector_name, detected_at, severity, summary, details) "
                "VALUES (:d, :t, 'warning', 'x', :j)"
            ), {
                "d": DISPATCH_EXCEPTION_DETECTOR,
                "t": (now - timedelta(minutes=5)).isoformat(),
                "j": json.dumps({"exception_type": "BinanceLiveError"}),
            })
        await s.commit()

    findings = await detect_dispatch_error_rate(factory)
    assert len(findings) == 1
    assert findings[0].severity == "warning"
    assert "hit 7 times" in findings[0].summary


# ---- C2 tests -----------------------------------------------------------


@pytest.mark.asyncio
async def test_c2_all_neutral_universe_alarms_critical() -> None:
    """Every prediction over the lookback window is NEUTRAL → critical."""
    engine = await _mk_predictions_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        for i in range(50):
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'NEUTRAL', 0.0, 0.5)"
            ), {
                "sym": f"SYM{i:03d}/USDT",
                "t": (now - timedelta(minutes=5)).isoformat(),
            })
        await s.commit()

    findings = await detect_score_distribution_anomaly(factory)
    assert len(findings) == 1
    assert findings[0].severity == "critical"
    assert "predictor degradation" in findings[0].summary


@pytest.mark.asyncio
async def test_c2_healthy_score_mix_no_finding() -> None:
    """Realistic mix of LONG / SHORT / NEUTRAL → no finding."""
    engine = await _mk_predictions_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        rows = [
            ("SYM001/USDT", "LONG", 0.35),
            ("SYM002/USDT", "SHORT", -0.42),
            ("SYM003/USDT", "NEUTRAL", 0.02),
        ]
        for _ in range(15):  # 45 rows > 30 sample-size floor
            for sym, direction, score in rows:
                await s.execute(sa.text(
                    "INSERT INTO predictions "
                    "(symbol, timeframe, ts, direction, final_score, "
                    " confidence) "
                    "VALUES (:sym, '1h', :t, :d, :s, 0.6)"
                ), {
                    "sym": sym, "d": direction, "s": score,
                    "t": (now - timedelta(minutes=5)).isoformat(),
                })
        await s.commit()

    findings = await detect_score_distribution_anomaly(factory)
    assert findings == []


@pytest.mark.asyncio
async def test_c2_below_sample_size_floor_no_finding() -> None:
    """Too few predictions in the window → other detectors handle it."""
    engine = await _mk_predictions_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        for i in range(5):  # < 30 sample-size floor
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'NEUTRAL', 0.0, 0.5)"
            ), {
                "sym": f"SYM{i}/USDT",
                "t": (now - timedelta(minutes=5)).isoformat(),
            })
        await s.commit()

    findings = await detect_score_distribution_anomaly(factory)
    assert findings == []


# ---- C3 tests -----------------------------------------------------------


@pytest.mark.asyncio
async def test_c3_stale_symbol_alarms_warning(bypass_c3_boot_grace) -> None:
    """SUBSET stale (per-symbol drop) → warning. Original C3 value."""
    engine = await _mk_predictions_engine(
        seed_universe=["FRESHUSDT", "STALEUSDT"],
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        # Fresh: 30-min old on 1h TF → fresh
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('FRESH/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(minutes=30)).isoformat()})
        # Stale: 3-hr old on 1h TF → stale (>2h)
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('STALE/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(hours=3)).isoformat()})
        # A HEALTHY SINGLETON (2026-12-06). This test is not about the
        # singleton, and before C3 could see a never-reported pair, an
        # unseeded BTC was invisible. It no longer is -- a system whose
        # singleton never ran is not the healthy baseline this test means.
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('BTC/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(minutes=30)).isoformat()})
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)
    assert len(findings) == 1
    assert findings[0].severity == "warning"
    assert findings[0].details is not None
    assert findings[0].details["stale_count"] == 1
    assert findings[0].details["class"] == "per_symbol_drop"
    sample = findings[0].details["sample"]
    assert any(item["symbol"] == "STALE/USDT" for item in sample)


async def _seed_one_stale_symbol(
    *, fresh_symbol: str, stale_symbol: str,
) -> async_sessionmaker:
    """Shared fixture for the dedup tests below — one fresh, one stale,
    identical shape to test_c3_stale_symbol_alarms_warning."""
    engine = await _mk_predictions_engine(
        seed_universe=[fresh_symbol.replace("/", ""), stale_symbol.replace("/", "")],
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"sym": fresh_symbol, "t": (now - timedelta(minutes=30)).isoformat()})
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"sym": stale_symbol, "t": (now - timedelta(hours=3)).isoformat()})
        # A HEALTHY SINGLETON (2026-12-06). This test is not about the
        # singleton, and before C3 could see a never-reported pair, an
        # unseeded BTC was invisible. It no longer is -- a system whose
        # singleton never ran is not the healthy baseline this test means.
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('BTC/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(minutes=30)).isoformat()})
        await s.commit()
    return factory


@pytest.mark.asyncio
async def test_c3_per_symbol_drop_suppresses_identical_repeat_tick(
    bypass_c3_boot_grace,
) -> None:
    """Alert-fatigue fix (2026-08-08): live confirmed ACE/BABY/BICO/ERA
    USDT/1h produced an unchanged per_symbol_drop warning every 5 minutes
    for weeks (BABYUSDT: 50+ days stale, unbroken). Back-to-back ticks
    with an IDENTICAL stale set must not both emit."""
    factory = await _seed_one_stale_symbol(
        fresh_symbol="FRESH/USDT", stale_symbol="STALE/USDT",
    )
    first = await detect_per_symbol_prediction_freshness(factory)
    assert len(first) == 1
    assert first[0].details["class"] == "per_symbol_drop"

    second = await detect_per_symbol_prediction_freshness(factory)
    assert second == []


@pytest.mark.asyncio
async def test_c3_per_symbol_drop_reemits_when_stale_set_changes(
    bypass_c3_boot_grace,
) -> None:
    """A genuinely NEW drop (different symbol) must still surface even
    though a per_symbol_drop finding was already emitted this session —
    dedup keys on the SET of stale pairs, not just "was there a finding
    before."""
    factory = await _seed_one_stale_symbol(
        fresh_symbol="FRESH/USDT", stale_symbol="STALE/USDT",
    )
    first = await detect_per_symbol_prediction_freshness(factory)
    assert len(first) == 1

    factory2 = await _seed_one_stale_symbol(
        fresh_symbol="FRESH/USDT", stale_symbol="OTHERSTALE/USDT",
    )
    second = await detect_per_symbol_prediction_freshness(factory2)
    assert len(second) == 1
    sample = second[0].details["sample"]
    assert any(item["symbol"] == "OTHERSTALE/USDT" for item in sample)


@pytest.mark.asyncio
async def test_c3_per_symbol_drop_reemits_after_reminder_interval(
    bypass_c3_boot_grace,
) -> None:
    """An UNCHANGED stale set must still get a periodic reminder rather
    than going permanently silent — otherwise a real, never-fixed drop
    (like the live BABYUSDT case) could vanish from operator attention
    entirely instead of just being throttled."""
    factory = await _seed_one_stale_symbol(
        fresh_symbol="FRESH/USDT", stale_symbol="STALE/USDT",
    )
    first = await detect_per_symbol_prediction_freshness(factory)
    assert len(first) == 1

    # Simulate the reminder interval having elapsed since the last emit.
    key = "per_symbol_drop"
    stale_set, _last_emitted = detectors_mod._C3_LAST_PER_SYMBOL_DROP[key]
    detectors_mod._C3_LAST_PER_SYMBOL_DROP[key] = (
        stale_set,
        datetime.now(timezone.utc) - timedelta(
            seconds=detectors_mod.C3_PER_SYMBOL_DROP_REMINDER_SECONDS + 1,
        ),
    )

    second = await detect_per_symbol_prediction_freshness(factory)
    assert len(second) == 1
    assert second[0].details["class"] == "per_symbol_drop"


@pytest.mark.asyncio
async def test_c3_all_symbols_fresh_no_finding(bypass_c3_boot_grace) -> None:
    universe = [f"SYM{i}USDT" for i in range(10)]
    engine = await _mk_predictions_engine(seed_universe=universe)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        for i in range(10):
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {
                "sym": f"SYM{i}/USDT",
                "t": (now - timedelta(minutes=30)).isoformat(),
            })
        # A HEALTHY SINGLETON (2026-12-06). This test is not about the
        # singleton, and before C3 could see a never-reported pair, an
        # unseeded BTC was invisible. It no longer is -- a system whose
        # singleton never ran is not the healthy baseline this test means.
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('BTC/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(minutes=30)).isoformat()})
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)
    assert findings == []


@pytest.mark.asyncio
async def test_c3_boot_grace_suppresses_all_findings(monkeypatch) -> None:
    """During boot grace, C3 returns [] even for definitely-stale rows.

    Regression against the 2026-07-24 prod-promotion #27 first tick that
    emitted 85 warnings because every prediction was pre-boot vintage.
    """
    monkeypatch.setattr(
        detectors_mod, "_container_uptime_seconds", lambda: 60.0,
    )
    engine = await _mk_predictions_engine(
        seed_universe=[f"OLD{i}USDT" for i in range(5)],
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        for i in range(5):
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {
                "sym": f"OLD{i}/USDT",
                "t": (now - timedelta(hours=6)).isoformat(),
            })
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)
    assert findings == []


@pytest.mark.asyncio
async def test_c3_universe_stall_first_tick_is_warning_not_critical(
    bypass_c3_boot_grace,
) -> None:
    """Streak gate: FIRST universe_stall observation emits WARNING,
    not CRITICAL. Guards against transient post-restart timing races
    (boot grace expiring seconds after the last hourly close aged past
    2× threshold) paging the operator + resetting the Phase 1 clock."""
    engine = await _mk_predictions_engine(
        seed_universe=[f"SYM{i}USDT" for i in range(5)],
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        for i in range(5):
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {
                "sym": f"SYM{i}/USDT",
                "t": (now - timedelta(hours=6)).isoformat(),
            })
        await s.execute(sa.text(
            "INSERT INTO worker_heartbeats "
            "(worker_name, beat_at, last_status) "
            "VALUES ('shadow_worker', :b, 'ok')"
        ), {"b": (now - timedelta(seconds=30)).isoformat()})
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)
    assert len(findings) == 1
    assert findings[0].severity == "warning", (
        f"first-tick universe_stall must be warning, not critical; got "
        f"{findings[0].severity}: {findings[0].summary}"
    )
    assert findings[0].details["class"] == "universe_stall_pending"
    assert findings[0].details["streak"] == 1
    assert findings[0].details["streak_threshold"] == 2


@pytest.mark.asyncio
async def test_c3_universe_stall_escalates_to_critical_on_second_tick(
    bypass_c3_boot_grace,
) -> None:
    """The N=2 streak crossing: two consecutive ticks with the universe
    stall condition holding → CRITICAL on tick 2."""
    engine = await _mk_predictions_engine(
        seed_universe=[f"SYM{i}USDT" for i in range(5)],
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        for i in range(5):
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {
                "sym": f"SYM{i}/USDT",
                "t": (now - timedelta(hours=6)).isoformat(),
            })
        await s.execute(sa.text(
            "INSERT INTO worker_heartbeats "
            "(worker_name, beat_at, last_status) "
            "VALUES ('shadow_worker', :b, 'ok')"
        ), {"b": (now - timedelta(seconds=30)).isoformat()})
        await s.commit()

    # Tick 1: warning (streak=1)
    first = await detect_per_symbol_prediction_freshness(factory)
    assert first[0].severity == "warning"
    assert first[0].details["streak"] == 1

    # Tick 2: critical (streak=2 crosses threshold)
    second = await detect_per_symbol_prediction_freshness(factory)
    assert second[0].severity == "critical", (
        f"second consecutive tick must escalate to critical, got "
        f"{second[0].severity}: {second[0].summary}"
    )
    assert "UNIVERSE STALL" in second[0].summary
    assert second[0].details["class"] == "universe_stall"
    assert second[0].details["streak"] == 2


@pytest.mark.asyncio
async def test_c3_universe_stall_streak_resets_on_clean_tick(
    bypass_c3_boot_grace,
) -> None:
    """A tick where the stall condition doesn't hold (e.g. fresh
    predictions arrived, or shadow_worker went stale) resets the streak.
    A subsequent stall observation must start from 1 again, not 2."""
    # Seed BOTH the stall symbols (SYM0..4/USDT) AND the recovery
    # symbol (OK/USDT) AND the tick-3 re-stall symbols (AGAIN0..4/USDT).
    engine = await _mk_predictions_engine(seed_universe=(
        [f"SYM{i}USDT" for i in range(5)]
        + ["OKUSDT"]
        + [f"AGAIN{i}USDT" for i in range(5)]
    ))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)

    # Tick 1: seed one universe-stall observation
    async with factory() as s:
        for i in range(5):
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {
                "sym": f"SYM{i}/USDT",
                "t": (now - timedelta(hours=6)).isoformat(),
            })
        await s.execute(sa.text(
            "INSERT INTO worker_heartbeats "
            "(worker_name, beat_at, last_status) "
            "VALUES ('shadow_worker', :b, 'ok')"
        ), {"b": (now - timedelta(seconds=30)).isoformat()})
        await s.commit()
    first = await detect_per_symbol_prediction_freshness(factory)
    assert first[0].details["streak"] == 1

    # Tick 2: a GENUINE recovery -- every fleet symbol and the singleton
    # fresh. This tick used to re-seed OK/USDT ALONE and assert no
    # findings, which leaves 10 of 11 fleet children producing nothing.
    # It passed only because C3 could not see a pair that had never
    # reported -- the test's idea of 'recovered' was calibrated against
    # the blind spot. The streak-reset it exists to check is unchanged.
    async with factory() as s:
        await s.execute(sa.text("DELETE FROM predictions"))
        for sym in ([f"SYM{i}/USDT" for i in range(5)] + ["OK/USDT"]
                    + [f"AGAIN{i}/USDT" for i in range(5)] + ["BTC/USDT"]):
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {"sym": sym, "t": (now - timedelta(minutes=30)).isoformat()})
        await s.commit()
    second = await detect_per_symbol_prediction_freshness(factory)
    assert second == [], "recovery tick should emit no findings"

    # Tick 3: re-seed the stall condition, assert streak restarts at 1
    async with factory() as s:
        await s.execute(sa.text("DELETE FROM predictions"))
        for i in range(5):
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {
                "sym": f"AGAIN{i}/USDT",
                "t": (now - timedelta(hours=6)).isoformat(),
            })
        await s.commit()
    third = await detect_per_symbol_prediction_freshness(factory)
    assert third[0].severity == "warning"
    assert third[0].details["streak"] == 1, (
        f"streak should restart at 1 after recovery, got "
        f"{third[0].details['streak']}"
    )


@pytest.mark.asyncio
async def test_c3_universe_scope_drops_out_of_universe_stales(
    bypass_c3_boot_grace,
) -> None:
    """Universe-scope fix (2026-07-24): symbols with predictions that
    are NOT in the current asset_universe snapshot must be ignored.

    Regression against the 2026-07-24 staging observation: 89 stale
    findings per tick, dominated by symbols like EDEN/USDT (63 days
    stale) that hadn't been in the universe for months. Real per-symbol
    drops were invisible in the noise.
    """
    engine = await _mk_predictions_engine(
        # Current universe: ONLY these two symbols
        seed_universe=["BTCUSDT", "ETHUSDT"],
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        # BTC/USDT: fresh, in universe → NOT stale
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('BTC/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(minutes=30)).isoformat()})
        # ETH/USDT: fresh, in universe → NOT stale
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('ETH/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(minutes=30)).isoformat()})
        # EDEN/USDT: MASSIVELY stale but NOT in universe → must be ignored
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('EDEN/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(days=63)).isoformat()})
        # ALT/USDT: same — stale but out of universe
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('ALT/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(days=56)).isoformat()})
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)
    assert findings == [], (
        f"expected no findings — every in-universe symbol is fresh, "
        f"out-of-universe stales must be dropped. Got {findings}"
    )


@pytest.mark.asyncio
async def test_c3_universe_scope_counts_only_in_universe_stales(
    bypass_c3_boot_grace,
) -> None:
    """Precision check: stale_count reflects ONLY in-universe (symbol, tf)
    pairs, not the union of live + dead history."""
    engine = await _mk_predictions_engine(
        seed_universe=["BTCUSDT", "ETHUSDT", "SOLUSDT"],
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        # BTC/USDT: fresh (in universe)
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('BTC/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(minutes=30)).isoformat()})
        # ETH/USDT: stale (in universe → counts)
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('ETH/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(hours=3)).isoformat()})
        # SOL/USDT: stale (in universe → counts)
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('SOL/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(hours=5)).isoformat()})
        # Ancient dropouts: not in universe, must be ignored
        for old_sym in ("EDEN/USDT", "ALT/USDT", "BABY/USDT"):
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:s, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {"s": old_sym, "t": (now - timedelta(days=30)).isoformat()})
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)
    assert len(findings) == 1
    # 2 stale (ETH, SOL) out of 3 in-universe → per_symbol_drop warning
    assert findings[0].severity == "warning"
    assert findings[0].details["class"] == "per_symbol_drop"
    assert findings[0].details["stale_count"] == 2, (
        f"stale_count must be 2 (ETH/SOL), got {findings[0].details['stale_count']}"
    )
    assert findings[0].details["total_pairs"] == 3, (
        f"total_pairs must be 3 (universe size), got "
        f"{findings[0].details['total_pairs']}"
    )
    # Sample must not include the ancient dropouts
    sample_syms = {item["symbol"] for item in findings[0].details["sample"]}
    assert sample_syms == {"ETH/USDT", "SOL/USDT"}


@pytest.mark.asyncio
async def test_c3_empty_universe_emits_anomaly_finding(
    bypass_c3_boot_grace,
) -> None:
    """Empty-universe guard: when asset_universe has zero USDT symbols
    (e.g. universe_refresh_task is down), C3 must NOT silently pass
    with zero findings. It emits a warning with class='universe_input_empty'.

    A detector that goes quiet because its input vanished is the worst
    failure mode — operator has no way to know detection stopped.
    """
    # NO seed_universe → asset_universe is empty
    engine = await _mk_predictions_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        # Add some predictions — these should NOT be evaluated because
        # the universe query returns empty first.
        for i in range(5):
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {
                "sym": f"SYM{i}/USDT",
                "t": (now - timedelta(hours=6)).isoformat(),
            })
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)
    assert len(findings) == 1, (
        f"empty universe must emit exactly one anomaly finding, got "
        f"{len(findings)}: {findings}"
    )
    assert findings[0].severity == "warning"
    assert findings[0].details["class"] == "universe_input_empty"
    assert "asset_universe" in findings[0].summary.lower() or (
        "empty" in findings[0].summary.lower()
    )


@pytest.mark.asyncio
async def test_c3_all_stale_without_fresh_shadow_worker_stays_warning(
    bypass_c3_boot_grace,
) -> None:
    """ALL symbols stale BUT shadow_worker heartbeat is ALSO stale/absent
    → warning, NOT critical. When the worker itself is down the watchdog
    already alarms; C3 should not double-alarm."""
    engine = await _mk_predictions_engine(
        seed_universe=[f"SYM{i}USDT" for i in range(5)],
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        for i in range(5):
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {
                "sym": f"SYM{i}/USDT",
                "t": (now - timedelta(hours=6)).isoformat(),
            })
        # NO shadow_worker heartbeat inserted → shadow_fresh = False
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)
    assert len(findings) == 1
    assert findings[0].severity == "warning"
    assert findings[0].details["class"] == "per_symbol_drop"
    assert findings[0].details["shadow_worker_fresh"] is False


# ---- C4 tests -----------------------------------------------------------


@pytest.mark.asyncio
async def test_c4_high_blocked_rate_alarms_info() -> None:
    """95% of telegram_signals blocked over the window → info.

    Sample size 20 is well above the C4_MIN_SAMPLE_SIZE guard.
    """
    engine = await _mk_telegram_signals_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        # 19 blocked + 1 approved = 95%
        for i in range(19):
            await s.execute(sa.text(
                "INSERT INTO telegram_signals "
                "(id, sent_at, response) VALUES (:i, :t, 'auto_skipped')"
            ), {"i": f"sig_blocked_{i}",
                "t": (now - timedelta(minutes=30)).isoformat()})
        await s.execute(sa.text(
            "INSERT INTO telegram_signals "
            "(id, sent_at, response) VALUES ('sig_ok', :t, 'approved')"
        ), {"t": (now - timedelta(minutes=30)).isoformat()})
        await s.commit()

    findings = await detect_blocked_rate_anomaly(factory)
    assert len(findings) == 1
    assert findings[0].severity == "info"
    assert "19/20" in findings[0].summary


@pytest.mark.asyncio
async def test_c4_min_sample_guard_suppresses_small_windows() -> None:
    """2/2 = 100% blocked is noise, not detection. The min-sample guard
    must suppress the finding until at least C4_MIN_SAMPLE_SIZE signals
    exist in the lookback window.

    Regression against the 2026-07-24 prod-promotion #27 first tick that
    fired a 2/2 = 100% finding immediately after container boot.
    """
    engine = await _mk_telegram_signals_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        # 2 blocked out of 2 = 100%, but sample size < MIN_SAMPLE_SIZE
        for i in range(2):
            await s.execute(sa.text(
                "INSERT INTO telegram_signals "
                "(id, sent_at, response) VALUES (:i, :t, 'auto_skipped')"
            ), {"i": f"sig_early_{i}",
                "t": (now - timedelta(minutes=30)).isoformat()})
        await s.commit()

    findings = await detect_blocked_rate_anomaly(factory)
    assert findings == [], (
        f"expected no finding below min-sample threshold, got {findings}"
    )


@pytest.mark.asyncio
async def test_c4_normal_blocked_rate_no_finding() -> None:
    engine = await _mk_telegram_signals_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        for i in range(3):
            await s.execute(sa.text(
                "INSERT INTO telegram_signals "
                "(id, sent_at, response) VALUES (:i, :t, 'auto_skipped')"
            ), {"i": f"b{i}", "t": (now - timedelta(minutes=10)).isoformat()})
        for i in range(7):
            await s.execute(sa.text(
                "INSERT INTO telegram_signals "
                "(id, sent_at, response) VALUES (:i, :t, 'approved')"
            ), {"i": f"a{i}", "t": (now - timedelta(minutes=10)).isoformat()})
        await s.commit()

    findings = await detect_blocked_rate_anomaly(factory)
    assert findings == []


@pytest.mark.asyncio
async def test_c4_zero_dispatches_no_finding() -> None:
    """No signals in window → C4 must NOT alarm on div-by-zero."""
    engine = await _mk_telegram_signals_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    findings = await detect_blocked_rate_anomaly(factory)
    assert findings == []


# ---- C3 fleet-eligible scope tests (2026-07-28) -------------------------


@pytest.mark.asyncio
async def test_c3_does_not_page_on_a_symbol_the_fleet_does_not_run(
    bypass_c3_boot_grace,
) -> None:
    """A symbol OUTSIDE the running fleet must never be flagged stale.

    SAME PURPOSE AS THE TEST IT REPLACES, test_c3_ranks_21_plus_are_out_of
    _scope -- a regression for the permanent WARNING that fired every tick
    between 2026-07-27 and 07-28 for LINK/UNI/LTC (ranks 21-30). That test
    encoded "not in the fleet" as "asset_universe rank >= 20", which was
    TRUE when it was written.

    IT STOPPED BEING TRUE AND THE TEST KEPT PASSING. Phase 4 Task 5b moved
    the fleet to the liquidity-floor selector in live_fleet_universe, with
    no rank cutoff (keepalive.py:95 says so). The rank proxy and the
    property it stood for came apart, and the exact cry-wolf the test was
    written to prevent came back: measured on prod 2026-12-06, C3 had
    emitted 171 warnings in 30 days naming ADA/USDT (29h stale), PEPE/USDT
    (96.6 days) and U/USDT (98.0 days) -- three symbols the fleet
    deliberately does not run (ADA left the liquidity floor, PEPE trades as
    1000PEPEUSDT on futures, U is a stablecoin on the exclusion list).

    So this asserts the PROPERTY, fleet membership, not a proxy for it.
    """
    in_fleet = [f"IN{i}USDT" for i in range(20)]
    # GONE is in asset_universe's top-20 -- exactly like PEPE/U/ADA -- but
    # NOT in the fleet. That is the configuration that cried wolf.
    engine = await _mk_predictions_engine(
        seed_universe=in_fleet[:19] + ["GONEUSDT"],
        fleet_symbols=in_fleet,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        for sym in in_fleet:
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {"sym": sym.replace("USDT", "/USDT"),
                "t": (now - timedelta(minutes=30)).isoformat()})
        # A HEALTHY SINGLETON (2026-12-06). This test is not about the
        # singleton, and before C3 could see a never-reported pair, an
        # unseeded BTC was invisible. It no longer is -- a system whose
        # singleton never ran is not the healthy baseline this test means.
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('BTC/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(minutes=30)).isoformat()})
        # GONE: an ancient prediction, like PEPE's 96.6-day-old row.
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('GONE/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(days=97)).isoformat()})
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)
    assert findings == [], (
        "C3 paged on a symbol the fleet does not run -- the PEPE/U/ADA "
        f"cry-wolf. findings={findings}"
    )


@pytest.mark.asyncio
async def test_c3_btc_singleton_stays_expected_when_dropped_from_top_20(
    bypass_c3_boot_grace,
) -> None:
    """BTC/USDT/1h is handled by the singleton `live_worker` regardless
    of whether BTCUSDT is in the fleet's top-20 rank slice on any given
    day. DEFAULT_EXCLUDE (the fleet's "handled elsewhere" set) is
    unioned back into the expected set so C3 keeps monitoring BTC even
    if it drops out of the top-20 rank (rare but possible).

    Regression against a mis-implementation where the expected set is
    computed as `fleet_pairs - DEFAULT_EXCLUDE` and BTC goes dark for
    C3 on days it ranks below 20.
    """
    # 21-symbol universe where BTC is deliberately NOT in top-20 (rank
    # 20 — one past the cap). Every other slot is filler.
    universe = [f"FILL{i}USDT" for i in range(20)] + ["BTCUSDT"]
    # BTC is deliberately NOT in the fleet (2026-12-06). Before C3 read
    # live_fleet_universe this test seeded one list for everything; now
    # that the fleet is a separate table, seeding BTC into it would let
    # the test pass via the FLEET slice and stop exercising its actual
    # claim -- that BTC stays expected through the singleton alone.
    engine = await _mk_predictions_engine(
        seed_universe=universe,
        fleet_symbols=[f"FILL{i}USDT" for i in range(20)],
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        # All 20 filler symbols fresh.
        for i in range(20):
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {
                "sym": f"FILL{i}/USDT",
                "t": (now - timedelta(minutes=30)).isoformat(),
            })
        # BTC is stale (3 hours on 1h TF). Must be flagged even though
        # BTCUSDT is at rank 20 (out of top-20 fleet slice) — the
        # singleton is still expected to write it.
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('BTC/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(hours=3)).isoformat()})
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)
    assert len(findings) == 1, findings
    assert findings[0].severity == "warning"
    assert findings[0].details["stale_count"] == 1
    sample = findings[0].details["sample"]
    assert any(item["symbol"] == "BTC/USDT" for item in sample), (
        "BTC/USDT must remain expected via DEFAULT_EXCLUDE union even "
        "when it drops out of the top-20 fleet slice; got sample: "
        f"{sample}"
    )


# ---- C6 tests -------------------------------------------------------------


@pytest.mark.asyncio
async def test_c6_active_but_not_loaded_alarms_critical() -> None:
    """DB row is_active=TRUE, nothing loaded in-process → CRITICAL.

    Reproduces the exact incident this detector exists to catch: an
    OBS_DIM-incompatible checkpoint whose load_state_dict() raised, so
    app.rl.checkpoints module state stayed empty (get_active_policy_and_
    checkpoint() -> None) while the DB is_active flag was never cleared.
    """
    engine = await _mk_rl_checkpoints_engine()
    await _insert_rl_checkpoint(engine, id_=62, version="v1", is_active=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    # clear_active() via the autouse fixture already guarantees no pair
    # is loaded — assert the precondition explicitly for clarity.
    assert get_active_policy_and_checkpoint() is None

    findings = await detect_rl_checkpoint_load_health(factory)
    assert len(findings) == 1
    assert findings[0].severity == "critical"
    assert findings[0].detector_name == "rl_checkpoint_load_health"
    assert "62" in findings[0].summary
    assert findings[0].details is not None
    assert findings[0].details["db_checkpoint_id"] == 62
    assert findings[0].details["reason"] == "not_loaded"
    assert findings[0].details["loaded_checkpoint_id"] is None


@pytest.mark.asyncio
async def test_c6_active_but_mismatched_loaded_alarms_critical() -> None:
    """DB row is_active=TRUE, but the loaded pair is a DIFFERENT
    checkpoint id/version → CRITICAL (stale module state or a race)."""
    engine = await _mk_rl_checkpoints_engine()
    await _insert_rl_checkpoint(engine, id_=62, version="v1", is_active=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    dummy_model = object()
    set_active(dummy_model, ActiveRlCheckpoint(
        id=7, model_name="ppo_policy_v1", version="v-old",
        sha256="1" * 64, checkpoint_uri="file:///tmp/old.pt",
    ))

    findings = await detect_rl_checkpoint_load_health(factory)
    assert len(findings) == 1
    assert findings[0].severity == "critical"
    assert findings[0].details["reason"] == "mismatch"
    assert findings[0].details["db_checkpoint_id"] == 62
    assert findings[0].details["loaded_checkpoint_id"] == 7


@pytest.mark.asyncio
async def test_c6_loaded_matches_db_active_no_finding() -> None:
    """DB row is_active=TRUE AND the loaded pair matches it exactly →
    healthy state, no finding."""
    engine = await _mk_rl_checkpoints_engine()
    await _insert_rl_checkpoint(engine, id_=62, version="v1", is_active=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    dummy_model = object()
    set_active(dummy_model, ActiveRlCheckpoint(
        id=62, model_name="ppo_policy_v1", version="v1",
        sha256="2" * 64, checkpoint_uri="file:///tmp/x.pt",
    ))

    findings = await detect_rl_checkpoint_load_health(factory)
    assert findings == []


@pytest.mark.asyncio
async def test_c6_no_active_row_no_finding() -> None:
    """No rl_checkpoints row with is_active=TRUE at all → normal
    pre-training-bootstrap state, must NOT manufacture a false positive."""
    engine = await _mk_rl_checkpoints_engine()
    # Table exists but is empty — no rows inserted at all.
    factory = async_sessionmaker(engine, expire_on_commit=False)

    findings = await detect_rl_checkpoint_load_health(factory)
    assert findings == []


@pytest.mark.asyncio
async def test_c6_inactive_row_present_no_finding() -> None:
    """A checkpoint row exists but is_active=FALSE (e.g. a deactivated or
    never-activated checkpoint) → not scanned at all, no finding."""
    engine = await _mk_rl_checkpoints_engine()
    await _insert_rl_checkpoint(engine, id_=62, version="v1", is_active=False)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    findings = await detect_rl_checkpoint_load_health(factory)
    assert findings == []


# ---- C3 at 15m: the singleton's coverage must follow the lane ----------
#
# STEP 0 of the 2026-11-14 15m-lane work order. The point of these tests
# is not that the fix works -- it is that the FAILURE WAS SEEN FIRST.
# Both were run against the pre-fix detector and both went red; the
# silence one is the dangerous half, because a capacity model that has
# never been observed wrong at 15m is not evidence.


async def _c3_singleton_dropped_out_at_15m():
    """Universe of 20 non-BTC symbols; BTC/USDT/15m exists and is STALE.

    This is the exact condition `DEFAULT_EXCLUDE` exists to cover: the
    fleet does not carry BTC (it is excluded), the singleton does, and
    on the rare day BTC falls out of the top-20 the fleet slice stops
    covering it too. At 1h the hardcoded ("BTC/USDT", "1h") catches it.
    At 15m that constant names a pair nothing produces, so the
    singleton's real pair falls outside `expected_pairs` and the
    `continue` in the scan skips it -- silently.

    Staleness is hand-derived, not eyeballed: the 15m threshold is
    _TF_SECONDS["15m"] * C3_TIMEFRAME_MULTIPLIER = 900 * 2 = 1800s, so
    a 2-hour-old bar is 7200s, 4x over. The fleet symbol is 5 minutes
    old = 300s, well under, so exactly one pair is stale and the
    universe-stall branch (which needs a majority stale) cannot fire.
    """
    alts = [f"ALT{i}USDT" for i in range(20)]
    engine = await _mk_predictions_engine(seed_universe=alts)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('BTC/USDT', '15m', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(hours=2)).isoformat()})
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('ALT0/USDT', '15m', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(minutes=5)).isoformat()})
        await s.commit()
    return factory


@pytest.mark.asyncio
async def test_c3_pages_on_a_stale_SINGLETON_at_15m(
    bypass_c3_boot_grace, monkeypatch,
) -> None:
    """The singleton's expected pair must follow the configured lane.

    RAN RED BEFORE THE FIX: the detector returned zero findings while
    BTC/USDT/15m sat 4x past its staleness threshold, because
    `expected_pairs` contained ("BTC/USDT", "1h") -- a pair nothing
    produces at 15m -- and the real pair was skipped by the
    not-in-expected `continue`.
    """
    # PATCHES THE REAL SOURCE, not `_c3_lane_timeframe`. Patching the
    # helper made two mutants SURVIVE -- hardcoding the helper's body
    # back to '1h', and making the fleet slice ignore the lane -- both
    # invisible because the patch replaced the function under test.
    # Driving the real constant exercises the whole chain: late read
    # -> lane_tf -> fleet slice -> singleton.
    _set_lane(monkeypatch, "15m")
    factory = await _c3_singleton_dropped_out_at_15m()

    findings = await detect_per_symbol_prediction_freshness(factory)

    assert len(findings) == 1, (
        "C3 is SILENT about a stale singleton at 15m. The fleet does not "
        "carry BTC and the top-20 slice no longer does either, so "
        "DEFAULT_EXCLUDE is the only thing covering it -- and it names "
        f"the 1h pair. findings={findings}"
    )
    sample = findings[0].details["sample"]
    assert any(
        i["symbol"] == "BTC/USDT" and i["timeframe"] == "15m" for i in sample
    ), sample
    # Hand-derived: 900s * 2 + 120s close-to-write slack = 1920s.
    btc = next(i for i in sample if i["symbol"] == "BTC/USDT")
    assert btc["threshold_seconds"] == 1920, btc
    assert btc["age_seconds"] >= 7000, btc


@pytest.mark.asyncio
async def test_c3_does_not_expect_a_pair_the_lane_cannot_produce(
    bypass_c3_boot_grace, monkeypatch,
) -> None:
    """The mirror: no 1h expectation survives a 15m lane.

    RAN RED BEFORE THE FIX for the opposite reason to its sibling --
    ("BTC/USDT", "1h") stayed in `expected_pairs`, so a historical 1h
    row that nothing will ever refresh again reads as permanently
    stale. Cry-wolf and silence come from the same hardcoded constant,
    and fixing only the half that pages would leave a standing false
    positive that trains the operator to ignore C3.
    """
    # PATCHES THE REAL SOURCE, not `_c3_lane_timeframe`. Patching the
    # helper made two mutants SURVIVE -- hardcoding the helper's body
    # back to '1h', and making the fleet slice ignore the lane -- both
    # invisible because the patch replaced the function under test.
    # Driving the real constant exercises the whole chain: late read
    # -> lane_tf -> fleet slice -> singleton.
    _set_lane(monkeypatch, "15m")
    alts = [f"ALT{i}USDT" for i in range(20)]
    engine = await _mk_predictions_engine(seed_universe=alts)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        # A fossil: BTC/USDT/1h from before the flip, never refreshed.
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('BTC/USDT', '1h', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(days=4)).isoformat()})
        # Everything the 15m lane is actually expected to produce, fresh.
        for a in alts:
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '15m', :t, 'LONG', 0.3, 0.6)"
            ), {"sym": a.replace("USDT", "/USDT"),
                "t": (now - timedelta(minutes=5)).isoformat()})
        await s.execute(sa.text(
            "INSERT INTO predictions "
            "(symbol, timeframe, ts, direction, final_score, confidence) "
            "VALUES ('BTC/USDT', '15m', :t, 'LONG', 0.3, 0.6)"
        ), {"t": (now - timedelta(minutes=5)).isoformat()})
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)

    assert findings == [], (
        "C3 flagged a 1h pair while the lane runs 15m. Nothing produces "
        "1h any more, so that row can only age -- a permanent false "
        f"positive. findings={findings}"
    )


@pytest.mark.asyncio
async def test_c3_pages_on_a_stale_FLEET_symbol_at_15m(
    bypass_c3_boot_grace, monkeypatch,
) -> None:
    """The fleet slice -- the bulk of the capacity model -- must follow the lane.

    ADDED BECAUSE A MUTANT SURVIVED. With only the two singleton tests,
    making the fleet slice build its pairs at a hardcoded '1h' changed
    nothing observable: the 15m rows fell out of `expected_pairs` and
    were skipped, and both tests asserted only on BTC. A capacity model
    whose 20-symbol bulk is unmonitored is the original failure wearing
    a different timeframe.

    Hand-derived: the 15m threshold is 900 * 2 = 1800s; the stale symbol
    is 2h = 7200s (4x over) and the other nineteen are 5min = 300s, so
    exactly one of twenty pairs is stale -- a per_symbol_drop, below the
    universe-stall ratio.
    """
    _set_lane(monkeypatch, "15m")
    alts = [f"ALT{i}USDT" for i in range(20)]
    engine = await _mk_predictions_engine(seed_universe=alts)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        for i, a in enumerate(alts):
            age = timedelta(hours=2) if i == 0 else timedelta(minutes=5)
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '15m', :t, 'LONG', 0.3, 0.6)"
            ), {"sym": a.replace("USDT", "/USDT"),
                "t": (now - age).isoformat()})
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)

    assert len(findings) == 1, (
        "C3 is silent about a stale FLEET symbol at 15m -- the 20-symbol "
        f"bulk of the capacity model is unmonitored. findings={findings}"
    )
    assert findings[0].details["class"] == "per_symbol_drop"
    sample = findings[0].details["sample"]
    assert any(
        i["symbol"] == "ALT0/USDT" and i["timeframe"] == "15m" for i in sample
    ), sample
    stale = next(i for i in sample if i["symbol"] == "ALT0/USDT")
    # 900 * 2 + 120s close-to-write slack.
    assert stale["threshold_seconds"] == 1920, stale



# ---- C3 population + never-reported (step 0, extended 2026-12-06) -----
#
# The first pass of step 0 fixed the TIMEFRAME factor of "20 x 1h". Both
# factors were wrong. Measured on prod 2026-12-06 08:32Z: C3's expected set
# (asset_universe top-20 + BTC) = 20 pairs; the actual fleet
# (live_fleet_universe, three cohorts) = 51 symbols; overlap 16. C3 was
# blind to 35 of 51 running symbols (68.6%), including all 7 futures_poll.
# And it could not see a pair that had NEVER written a row, because the scan
# iterates existing prediction rows -- the case its own docstring says it
# exists for ("a child that failed to spawn"). Straight after a 15m flip
# EVERY 15m pair has no rows, so that blind spot is total exactly when it
# matters. Every test below ran RED on the pre-extension detector.


def _fresh_rows(now, symbols, tf="1h", minutes=30):
    return [
        {"sym": sym.replace("USDT", "/USDT"),
         "t": (now - timedelta(minutes=minutes)).isoformat(), "tf": tf}
        for sym in symbols
    ]


async def _insert_rows(factory, rows):
    async with factory() as s:
        for r in rows:
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, :tf, :t, 'LONG', 0.3, 0.6)"
            ), r)
        await s.commit()


@pytest.mark.asyncio
async def test_c3_pages_on_a_stale_fleet_symbol_OUTSIDE_the_old_top20(
    bypass_c3_boot_grace,
) -> None:
    """A running fleet symbol that asset_universe never ranked must be watched.

    RAN RED before the extension: EXTRA is in live_fleet_universe (the
    fleet runs it) but not in asset_universe's top-20, so the old expected
    set excluded it and its stale row was skipped. 35 real symbols sat in
    exactly this position on prod.

    Hand-derived: 1h threshold = 3600 * 2 = 7200s; EXTRA is 3h = 10800s
    old; the other twenty and BTC are 30min = 1800s. Expected pairs: 21
    fleet symbols + the BTC singleton (not in this fleet) = 22; one stale.
    """
    ranked = [f"R{i}USDT" for i in range(20)]
    engine = await _mk_predictions_engine(
        seed_universe=ranked,
        fleet_symbols=ranked + ["EXTRAUSDT"],
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    await _insert_rows(factory, _fresh_rows(now, ranked + ["BTCUSDT"]) + [{
        "sym": "EXTRA/USDT", "tf": "1h",
        "t": (now - timedelta(hours=3)).isoformat(),
    }])

    findings = await detect_per_symbol_prediction_freshness(factory)

    assert len(findings) == 1, (
        "C3 is blind to a stale symbol the fleet RUNS but asset_universe "
        f"never ranked. findings={findings}"
    )
    sample = findings[0].details["sample"]
    assert [i["symbol"] for i in sample] == ["EXTRA/USDT"], sample
    assert findings[0].details["total_pairs"] == 22, findings[0].details


@pytest.mark.asyncio
async def test_c3_pages_on_a_fleet_pair_that_has_NEVER_reported(
    bypass_c3_boot_grace,
) -> None:
    """An expected pair with zero rows is the spawn failure C3 exists for.

    RAN RED before the extension: GHOST is in the fleet, has been for two
    snapshots, and has never written a prediction. The scan iterates
    existing rows, so a pair with none was never visited -- silent.

    The snapshots are old enough that no grace applies: latest is 3h old
    (> 7200s threshold) and GHOST is in the previous one too, so it has had
    every chance to report.
    """
    fleet = [f"F{i}USDT" for i in range(19)] + ["GHOSTUSDT"]
    engine = await _mk_predictions_engine(
        seed_universe=fleet, fleet_symbols=fleet,
        fleet_snapshot_age=timedelta(hours=3),
        prev_fleet_symbols=fleet, prev_snapshot_age=timedelta(hours=10),
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    # BTC fresh too, so the singleton is not the thing being reported.
    await _insert_rows(
        factory, _fresh_rows(now, fleet[:19] + ["BTCUSDT"]),
    )

    findings = await detect_per_symbol_prediction_freshness(factory)

    assert len(findings) == 1, (
        "C3 is SILENT about a fleet pair that has never written a single "
        f"prediction. findings={findings}"
    )
    sample = findings[0].details["sample"]
    ghost = [i for i in sample if i["symbol"] == "GHOST/USDT"]
    assert ghost, sample
    assert ghost[0]["never_reported"] is True, ghost
    assert ghost[0]["age_seconds"] is None, ghost
    # 20 fleet pairs + BTC singleton = 21 expected; one never reported.
    assert findings[0].details["total_pairs"] == 21, findings[0].details


@pytest.mark.asyncio
async def test_c3_grace_is_PER_SYMBOL_not_per_snapshot(
    bypass_c3_boot_grace,
) -> None:
    """Only a symbol NEW in the latest snapshot gets grace; members don't.

    The fleet refreshes roughly every 7h (prod snapshot times 2026-12-04 to
    12-06). A child for a symbol that just joined spawns on the next
    keepalive refresh and writes its first row at the next bar close, so
    for a short window it is legitimately absent -- flagging it would be a
    standing false positive after every refresh.

    But a BLANKET grace on snapshot age would also excuse every
    long-standing member for that window, roughly 2 bars after each of ~3.4
    refreshes a day -- about 7h/day of blindness on 1h. So the grace is per
    symbol: NEWBIE (in the 5-minute-old latest snapshot, absent from the
    previous one) is excused; VETERAN (in both) is not.
    """
    base = [f"B{i}USDT" for i in range(18)]
    engine = await _mk_predictions_engine(
        seed_universe=base,
        fleet_symbols=base + ["VETERANUSDT", "NEWBIEUSDT"],
        fleet_snapshot_age=timedelta(minutes=5),
        prev_fleet_symbols=base + ["VETERANUSDT"],
        prev_snapshot_age=timedelta(hours=7),
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    await _insert_rows(factory, _fresh_rows(now, base + ["BTCUSDT"]))

    findings = await detect_per_symbol_prediction_freshness(factory)

    assert len(findings) == 1, findings
    flagged = {i["symbol"] for i in findings[0].details["sample"]}
    assert flagged == {"VETERAN/USDT"}, (
        "the grace must excuse ONLY the symbol new in the latest snapshot. "
        f"flagged={flagged}"
    )


@pytest.mark.asyncio
async def test_c3_singleton_never_gets_snapshot_grace(
    bypass_c3_boot_grace,
) -> None:
    """The singleton runs regardless of the fleet; a fresh snapshot excuses nothing.

    BTC is handled by live_worker, not by the fleet, so it is never "new in
    the latest snapshot" -- it is not in the snapshot at all. If it has never
    reported, that is a dead singleton, and a fleet refresh five minutes ago
    has nothing to do with it.
    """
    fleet = [f"S{i}USDT" for i in range(20)]
    engine = await _mk_predictions_engine(
        seed_universe=fleet, fleet_symbols=fleet,
        fleet_snapshot_age=timedelta(minutes=5),
        prev_fleet_symbols=fleet,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    await _insert_rows(factory, _fresh_rows(now, fleet))  # no BTC row at all

    findings = await detect_per_symbol_prediction_freshness(factory)

    assert len(findings) == 1, findings
    sample = findings[0].details["sample"]
    assert [i["symbol"] for i in sample] == ["BTC/USDT"], sample
    assert sample[0]["never_reported"] is True, sample


@pytest.mark.asyncio
async def test_c3_whole_15m_fleet_failing_to_spawn_is_a_UNIVERSE_STALL(
    bypass_c3_boot_grace, monkeypatch,
) -> None:
    """After a 15m flip, if NO child spawns, C3 must escalate -- not whisper.

    The worst post-flip failure: the lane flips, the fleet comes back with
    zero 15m children, and every 15m pair has no rows. Before the extension
    that produced ZERO findings (nothing to iterate). It must instead be a
    universe stall, which escalates to CRITICAL and reaches Telegram.

    universe_stall needs the shadow_worker heartbeat fresh (producer alive,
    producing nothing), so one is seeded. Hand-derived: 21 expected, 21
    never reported, ratio 1.0 >= C3_UNIVERSE_STALL_RATIO.
    """
    _set_lane(monkeypatch, "15m")
    fleet = [f"Z{i}USDT" for i in range(20)]
    engine = await _mk_predictions_engine(
        seed_universe=fleet, fleet_symbols=fleet,
        fleet_snapshot_age=timedelta(hours=3), prev_fleet_symbols=fleet,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        await s.execute(sa.text(
            "INSERT INTO worker_heartbeats (worker_name, beat_at, last_status) "
            "VALUES ('shadow_worker', :t, 'ok')"
        ), {"t": (now - timedelta(seconds=30)).isoformat()})
        # Old 1h fossils exist -- the lane USED to run 1h. They must not
        # mask the empty 15m lane.
        for sym in fleet:
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {"sym": sym.replace("USDT", "/USDT"),
                "t": (now - timedelta(hours=1)).isoformat()})
        await s.commit()

    findings = await detect_per_symbol_prediction_freshness(factory)

    assert len(findings) == 1, findings
    d = findings[0].details
    assert d["class"] in ("universe_stall", "universe_stall_pending"), d
    assert d["stale_count"] == 21 and d["total_pairs"] == 21, d
    assert all(i["never_reported"] for i in d["sample"]), d["sample"]



@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("snapshot_age_min", "excused"),
    [
        # Hand-derived at 15m. Staleness allowance = 900 * 2 + 120 (close-
        # to-write slack) = 1920s (32m). Worst case to a NEW symbol's first
        # row = supervisor pickup (KEEPALIVE_REFRESH_SECONDS = 3600s) +
        # next bar close (900s) = 4500s (75m). Grace must therefore be
        # pickup + allowance = 3600 + 1920 = 5520s (92m).
        (45, True),    # 2700s: past the 32m allowance, inside pickup -- MUST excuse
        (80, True),    # 4800s: past the 75m worst case, inside the 92m grace
        (120, False),  # 7200s: beyond the grace -- a real never-spawned child
    ],
)
async def test_c3_new_symbol_grace_covers_SUPERVISOR_PICKUP_at_15m(
    bypass_c3_boot_grace, monkeypatch, snapshot_age_min, excused,
) -> None:
    """The never-reported grace must outlast the supervisor's pickup, not just one bar.

    FOUND BY CHECKING A TIMING ASSUMPTION, before shipping. The first
    version keyed the grace on the staleness allowance alone (2 bars). But
    a symbol that joins the fleet is not picked up until the keepalive /
    futures_poll supervisor re-reads the snapshot, every
    KEEPALIVE_REFRESH_SECONDS = 3600s -- and only then does its first bar
    close. At 15m that is up to 4500s against a 1800s grace: every fleet
    refresh that added a symbol would have produced a false never-reported
    warning, a standing cry-wolf on exactly the lane this work exists for.

    The 45-minute case ran RED on that version: 2700s >= 1800s, so the
    grace had expired and NEWBIE was flagged while its child had not yet
    been spawned. The 120-minute case pins the other side -- the grace is
    bounded, and a child that still has no rows at 2h is a real failure.
    """
    _set_lane(monkeypatch, "15m")
    base = [f"G{i}USDT" for i in range(19)]
    engine = await _mk_predictions_engine(
        seed_universe=base,
        fleet_symbols=base + ["NEWBIEUSDT"],
        fleet_snapshot_age=timedelta(minutes=snapshot_age_min),
        prev_fleet_symbols=base,
        prev_snapshot_age=timedelta(hours=8),
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    await _insert_rows(
        factory, _fresh_rows(now, base + ["BTCUSDT"], tf="15m", minutes=5),
    )

    findings = await detect_per_symbol_prediction_freshness(factory)

    if excused:
        assert findings == [], (
            f"NEWBIE flagged never-reported {snapshot_age_min}min after "
            "joining -- inside the supervisor's pickup window, so its child "
            f"may not exist yet. findings={findings}"
        )
    else:
        assert len(findings) == 1, findings
        flagged = [i for i in findings[0].details["sample"]
                   if i["symbol"] == "NEWBIE/USDT"]
        assert flagged and flagged[0]["never_reported"] is True, findings


# ---- C3 windows that must follow the lane (2026-12-06 work order item 4) --
#
# The per-pair staleness window was already lane-derived. Two things around
# it were not: the BOOT GRACE (a fixed 3900s, sized for 1h) and the bar-
# close edge (no allowance for the row being written after the close).
# Expected values below are hand-derived from the lane's bar length; none
# is read back from the code under test.


def _all_stale_at(now, symbols, tf):
    return [
        {"sym": sym.replace("USDT", "/USDT"),
         "t": (now - timedelta(hours=6)).isoformat(), "tf": tf}
        for sym in symbols
    ]


@pytest.mark.parametrize(
    ("lane", "uptime", "evaluates"),
    [
        # 15m: 900 + 300 = 1200s.
        ("15m", 1199.0, False),
        ("15m", 1200.0, True),
        # 1h: 3600 + 300 = 3900s -- unchanged from the old fixed value.
        ("1h", 3899.0, False),
        ("1h", 3900.0, True),
    ],
)
@pytest.mark.asyncio
async def test_c3_boot_grace_is_ONE_LANE_BAR_plus_slack(
    monkeypatch, lane, uptime, evaluates,
) -> None:
    """The grace after a container start must be sized on the lane's bar.

    RAN RED on the fixed 3600 + 300: at 15m and 1200s uptime C3 was still
    suppressed, and stayed so until 3900s -- 65 minutes, four 15m bars,
    after every container start. The flip IS a container start, so a 15m
    fleet that failed to spawn was invisible to C3 for the first hour.
    """
    _set_lane(monkeypatch, lane)
    monkeypatch.setattr(detectors_mod, "_container_uptime_seconds", lambda: uptime)
    syms = [f"S{i}USDT" for i in range(5)]
    engine = await _mk_predictions_engine(seed_universe=syms)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    await _insert_rows(factory, _all_stale_at(now, syms + ["BTCUSDT"], lane))

    findings = await detect_per_symbol_prediction_freshness(factory)

    view = detectors_mod.c3_running_view()
    assert view["boot_grace_s"] == {"15m": 1200, "1h": 3900}[lane], view
    if evaluates:
        assert findings, f"C3 still suppressed at {uptime}s on {lane}"
        assert view["suppressed"] is False, view
    else:
        assert findings == [], findings
        assert view["suppressed"] is True, view


def test_every_supported_lane_has_a_bar_length_C3_can_size() -> None:
    """_c3_boot_grace_seconds indexes _TF_SECONDS with no fallback, on purpose.

    So a lane added to the validator without a bar length here must fail
    HERE, not as a KeyError inside the healer tick.
    """
    from app.config import SUPPORTED_LIVE_LANE_TIMEFRAMES

    missing = [tf for tf in SUPPORTED_LIVE_LANE_TIMEFRAMES
               if tf not in detectors_mod._TF_SECONDS]
    assert missing == [], missing


@pytest.mark.parametrize(
    ("lane", "bar_s", "past_two_bars_s", "stale"),
    [
        # The prod transients, 14 days to 2026-12-06: 57s and 104s were
        # the smallest and largest margins past 2 bars. On time, not stale.
        ("15m", 900, 57, False),
        ("15m", 900, 104, False),
        # 2 * 900 + 120 = 1920s: 140s past two bars is a missed write.
        ("15m", 900, 140, True),
        ("1h", 3600, 104, False),
        ("1h", 3600, 140, True),
    ],
)
@pytest.mark.asyncio
async def test_c3_does_not_warn_on_a_row_still_being_written_after_the_close(
    bypass_c3_boot_grace, monkeypatch, lane, bar_s, past_two_bars_s, stale,
) -> None:
    """A healthy pair's newest bar-open is exactly 2 bars old at the close.

    predictions.ts is the bar OPEN. At the instant bar N+1 closes, the
    newest row is still bar N-1's (2 bars old) until bar N+1's row lands,
    ~20-80s later. With no allowance, every healer tick in that gap warned
    about on-time pairs: 16 C3 warnings in 14 days on prod at 1h, and at
    15m there are four times the closes.

    RAN RED with the slack at 0: the 57s and 104s cases were flagged.
    """
    _set_lane(monkeypatch, lane)
    fleet = [f"F{i}USDT" for i in range(19)]
    engine = await _mk_predictions_engine(seed_universe=fleet)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    await _insert_rows(factory, _fresh_rows(now, fleet, tf=lane, minutes=5))
    await _insert_rows(factory, [{
        "sym": "BTC/USDT", "tf": lane,
        "t": (now - timedelta(seconds=2 * bar_s + past_two_bars_s)).isoformat(),
    }])

    findings = await detect_per_symbol_prediction_freshness(factory)

    if not stale:
        assert findings == [], findings
        return
    assert len(findings) == 1, findings
    (btc,) = [i for i in findings[0].details["sample"] if i["symbol"] == "BTC/USDT"]
    assert btc["threshold_seconds"] == 2 * bar_s + 120, btc


@pytest.mark.asyncio
async def test_c3_running_view_is_what_THIS_process_evaluated(
    bypass_c3_boot_grace, monkeypatch,
) -> None:
    """The healer heartbeat publishes this view; the read-back trusts it.

    Hand-derived: fleet of 4 + the BTC singleton = 5 expected pairs, all on
    15m. Two are fresh, A2 is 1h old (3600s > 1920s, stale), A3 has no
    row (never-reported), and BTC is fresh -- so 5 evaluated, 1 stale,
    1 never-reported. The snapshot is 8h old (28,800s), past the new-
    symbol grace of 1920 + 3600 = 5520s, so nothing is excused.
    """
    _set_lane(monkeypatch, "15m")
    fleet = ["A0USDT", "A1USDT", "A2USDT", "A3USDT"]
    engine = await _mk_predictions_engine(
        seed_universe=fleet, fleet_snapshot_age=timedelta(hours=8),
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    await _insert_rows(factory, _fresh_rows(now, ["A0USDT", "A1USDT", "BTCUSDT"],
                                            tf="15m", minutes=5))
    await _insert_rows(factory, _fresh_rows(now, ["A2USDT"], tf="15m", minutes=60))

    await detect_per_symbol_prediction_freshness(factory)

    view = detectors_mod.c3_running_view()
    view.pop("evaluated_at")
    assert view == {
        "lane": "15m", "boot_grace_s": 1200, "suppressed": False,
        "expected": 5, "expected_timeframes": ["15m"],
        "pairs_evaluated": 5, "stale": 1, "never_reported": 1,
    }, view


# ---- C3: a symbol REJOINING the fleet (2026-12-10) ------------------------
#
# Found by the 24h re-read: every C3 warning in the 96h after #624 that was
# not a bar-close transient (18 of 29) was a symbol that left the fleet and
# came back. Its newest row is from the earlier stint -- 8 hours to 81 days
# old -- and its child has not spawned yet. The new-symbol grace covered
# only pairs with NO rows, so these were flagged every time.


def _rejoin_fleet():
    base = [f"R{i}USDT" for i in range(19)]
    return base, base + ["BACKUSDT"]


@pytest.mark.parametrize(
    ("snapshot_age", "was_in_previous", "flagged"),
    [
        # Rejoined in the latest snapshot, 10 min old: child still spawning.
        (timedelta(minutes=10), False, False),
        # Grace at 1h = 7320s staleness + 3600s pickup = 10920s. At 4h
        # (14400s) it has expired: still silent is a real failed spawn.
        (timedelta(hours=4), False, True),
        # NOT a rejoin -- in the fleet all along and silent for 3 days. The
        # exclusion is for rejoins only, never a blanket one for a young
        # snapshot, or every refresh would blind C3 to real drops.
        (timedelta(minutes=10), True, True),
    ],
)
@pytest.mark.asyncio
async def test_c3_excuses_a_REJOINING_symbol_while_its_child_spawns(
    bypass_c3_boot_grace, snapshot_age, was_in_previous, flagged,
) -> None:
    base, fleet = _rejoin_fleet()
    engine = await _mk_predictions_engine(
        seed_universe=base,
        fleet_symbols=fleet,
        fleet_snapshot_age=snapshot_age,
        prev_fleet_symbols=fleet if was_in_previous else base,
        prev_snapshot_age=timedelta(hours=8),
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    await _insert_rows(factory, _fresh_rows(now, base + ["BTCUSDT"]))
    await _insert_rows(factory, _fresh_rows(now, ["BACKUSDT"], minutes=3 * 24 * 60))

    findings = await detect_per_symbol_prediction_freshness(factory)

    if not flagged:
        assert findings == [], findings
        return
    assert len(findings) == 1, findings
    assert [i["symbol"] for i in findings[0].details["sample"]] == ["BACK/USDT"]


@pytest.mark.asyncio
async def test_c3_a_REJOIN_does_not_hide_a_whole_fleet_stall(
    bypass_c3_boot_grace,
) -> None:
    """Excused must mean not counted, or a rejoin dilutes the stall ratio.

    Hand-derived: 19 fleet pairs + BTC = 20 evaluated and all 20 stale,
    so the ratio is 20/20 = 100% and the second tick is CRITICAL. If the
    excused rejoin were counted, the ratio would be 20/21 = 95%, and a
    fleet that had stopped entirely would read as a per-symbol drop.
    """
    base, fleet = _rejoin_fleet()
    engine = await _mk_predictions_engine(
        seed_universe=base,
        fleet_symbols=fleet,
        fleet_snapshot_age=timedelta(minutes=10),
        prev_fleet_symbols=base,
        prev_snapshot_age=timedelta(hours=8),
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    await _insert_rows(factory, _fresh_rows(now, base + ["BTCUSDT"], minutes=5 * 60))
    await _insert_rows(factory, _fresh_rows(now, ["BACKUSDT"], minutes=3 * 24 * 60))
    async with factory() as s:
        await s.execute(sa.text(
            "INSERT INTO worker_heartbeats (worker_name, beat_at, last_status) "
            "VALUES ('shadow_worker', :b, 'ok')"
        ), {"b": (now - timedelta(seconds=30)).isoformat()})
        await s.commit()

    await detect_per_symbol_prediction_freshness(factory)  # streak 1
    findings = await detect_per_symbol_prediction_freshness(factory)  # streak 2

    assert len(findings) == 1, findings
    assert findings[0].severity == "critical", findings
    assert findings[0].details["stale_count"] == 20, findings
    assert findings[0].details["total_pairs"] == 20, findings
    assert "BACK/USDT" not in [i["symbol"] for i in findings[0].details["sample"]]


# ---- a check that cannot look must not say all is well ------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("detect", [
    detect_dispatch_error_rate,
    detect_score_distribution_anomaly,
    detect_per_symbol_prediction_freshness,
    detect_blocked_rate_anomaly,
    detect_rl_checkpoint_load_health,
])
async def test_a_check_that_cannot_look_says_so(detect, bypass_c3_boot_grace):
    """It used to return "found nothing", so the healer never knew."""
    empty = create_async_engine("sqlite+aiosqlite:///:memory:")
    with pytest.raises(sa.exc.OperationalError):
        await detect(async_sessionmaker(empty, expire_on_commit=False))


@pytest.mark.asyncio
@pytest.mark.parametrize("table", ["live_fleet_universe", "worker_heartbeats"])
async def test_c3_says_so_when_it_cannot_read_one_of_its_inputs(
    table, bypass_c3_boot_grace,
):
    engine = await _mk_predictions_engine(seed_universe=["BTCUSDT"])
    async with engine.begin() as conn:
        await conn.execute(sa.text(f"DROP TABLE {table}"))
    with pytest.raises(sa.exc.OperationalError):
        await detect_per_symbol_prediction_freshness(
            async_sessionmaker(engine, expire_on_commit=False),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("stale, severity", [(4, "warning"), (5, "critical")])
async def test_c3_half_the_fleet_stale_is_critical(
    stale, severity, bypass_c3_boot_grace,
) -> None:
    """57 of 58 pairs stale used to be a warning, because only 58 of 58 was not."""
    engine = await _mk_predictions_engine(
        seed_universe=[f"SYM{i}USDT" for i in range(9)],
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        names = ["BTC/USDT"] + [f"SYM{i}/USDT" for i in range(9)]
        for i, sym in enumerate(names):
            age = timedelta(hours=6) if i < stale else timedelta(minutes=50)
            await s.execute(sa.text(
                "INSERT INTO predictions "
                "(symbol, timeframe, ts, direction, final_score, confidence) "
                "VALUES (:sym, '1h', :t, 'LONG', 0.3, 0.6)"
            ), {"sym": sym, "t": (now - age).isoformat()})
        await s.execute(sa.text(
            "INSERT INTO worker_heartbeats (worker_name, beat_at, last_status) "
            "VALUES ('shadow_worker', :b, 'ok')"
        ), {"b": (now - timedelta(seconds=30)).isoformat()})
        await s.commit()
    found = [
        f for _ in range(2)
        for f in await detect_per_symbol_prediction_freshness(factory)
    ]
    assert found[-1].severity == severity
    assert found[-1].details["total_pairs"] == 10
