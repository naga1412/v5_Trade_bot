"""The healer heartbeat must carry C3's OWN view of the lane.

The 15m lane read-back (scripts/lane_readback.py) reads the healer's lane
from this heartbeat, because recomputing it in a fresh interpreter reads
the container's env -- not what the running process resolved.
"""
from __future__ import annotations

import pytest

from app.healer import detectors as detectors_mod
from app.healer import runner as runner_mod


class _Stop(Exception):
    pass


@pytest.mark.asyncio
async def test_heartbeat_publishes_the_c3_view_from_the_same_tick(monkeypatch) -> None:
    seen = {"lane": "15m", "boot_grace_s": 1200, "suppressed": False, "expected": 54}

    async def fake_tick(_sf):
        # Stands in for C3 running inside the tick: it leaves its view.
        detectors_mod._C3_LAST_VIEW.clear()
        detectors_mod._C3_LAST_VIEW.update(seen)
        return {"C3_per_symbol_prediction_freshness": 0}

    beats: list[dict] = []

    async def fake_beat(_sf, name, *, status, details):
        beats.append({"name": name, "status": status, "details": details})

    async def stop(_s):
        raise _Stop

    monkeypatch.setattr(runner_mod, "run_one_tick", fake_tick)
    monkeypatch.setattr(runner_mod, "record_heartbeat", fake_beat)
    try:
        with pytest.raises(_Stop):
            await runner_mod.run_healer_detector_loop(session_factory=None, _sleep=stop)
    finally:
        detectors_mod._C3_LAST_VIEW.clear()

    assert beats == [{
        "name": "healer_detector_task", "status": "ok",
        "details": {"tick_counts": {"C3_per_symbol_prediction_freshness": 0}, "c3": seen},
    }], beats
