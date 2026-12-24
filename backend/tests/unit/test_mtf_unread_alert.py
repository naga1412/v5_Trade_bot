"""A card withheld for missing MTF data must reach the operator's phone.

Withholding is silent by nature: no card looks exactly like no signal. The
outage this guards against ran for days without anyone noticing, and that was
while cards were still going OUT.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.scoring.mtf_confluence import TIMEFRAMES
from app.trading.execution import glue, mtf_unread_alert as alert
from app.ws import live_prediction
from tests.unit.test_live_prediction_dispatch_hook import (
    _factory,
    _pred,
    _vault_loaded,
)

T0 = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
DETAIL = "6 of 6 timeframes unread (5m, 15m, 1h, 4h, 1d, 1w); cannot decide x"


@pytest.fixture(autouse=True)
def _clean():
    alert.reset_for_tests()
    glue.reset_vault_cache_for_tests()
    yield
    alert.reset_for_tests()
    glue.reset_vault_cache_for_tests()


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []

    async def fake(message: str, *, level: str = "warning") -> bool:
        out.append((level, message))
        await asyncio.sleep(0)
        return True

    monkeypatch.setattr(alert, "alert_admin", fake)
    return out


async def _report(symbol: str = "SOL/USDT", at: datetime = T0) -> None:
    await alert.report_unsent_card(symbol, "SHORT", DETAIL, now=at)


async def test_it_says_which_card_and_why_at_the_level_that_reaches_a_phone(
    sent: list[tuple[str, str]],
) -> None:
    await _report()
    assert len(sent) == 1
    level, message = sent[0]
    assert level == "critical", "lower levels never reach Telegram"
    assert "SOL/USDT SHORT" in message and DETAIL in message


async def test_a_whole_fleet_held_at_one_close_is_one_alert(
    sent: list[tuple[str, str]],
) -> None:
    await asyncio.gather(*[_report(f"S{i}/USDT") for i in range(47)])
    assert len(sent) == 1


async def test_the_next_alert_comes_after_an_hour_and_counts_what_it_skipped(
    sent: list[tuple[str, str]],
) -> None:
    await _report(at=T0)
    await _report(at=T0 + timedelta(minutes=15))
    await _report(at=T0 + timedelta(minutes=59))
    assert len(sent) == 1
    await _report(at=T0 + timedelta(minutes=60))
    assert len(sent) == 2
    assert "3 cards" in sent[1][1], "the two it skipped, plus this one"


async def test_an_alert_that_did_not_go_out_is_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def fails_once(message: str, *, level: str) -> bool:
        calls.append(message)
        return len(calls) > 1

    monkeypatch.setattr(alert, "alert_admin", fails_once)
    await _report(at=T0)
    await _report(at=T0 + timedelta(seconds=1))
    await _report(at=T0 + timedelta(seconds=2))
    assert len(calls) == 2
    assert "2 cards" in calls[1]


async def _dispatch(monkeypatch: pytest.MonkeyPatch, outcome: str,
                    **pred_fields: Any) -> SimpleNamespace:
    _vault_loaded()
    seen = SimpleNamespace(recorded=[], signals=[])

    async def fake_dispatch(_session: Any, **_: Any) -> Any:
        return SimpleNamespace(outcome=outcome, detail=DETAIL)

    async def fake_record(_factory: Any, **kw: Any) -> None:
        seen.recorded.append(kw["outcome"])

    def fake_gates(signal: Any, *_: Any, **__: Any) -> list[Any]:
        seen.signals.append(signal)
        return []

    monkeypatch.setattr(live_prediction, "dispatch_if_eligible", fake_dispatch)
    monkeypatch.setattr(live_prediction, "record_dispatch_decision", fake_record)
    monkeypatch.setattr(live_prediction, "evaluate_all_gates", fake_gates)
    pred = _pred(direction="SHORT")
    for k, v in pred_fields.items():
        setattr(pred, k, v)
    await live_prediction._maybe_dispatch(_factory(), pred=pred, layer_payload={})
    return seen


async def test_the_live_lane_reports_a_held_card(
    monkeypatch: pytest.MonkeyPatch, sent: list[tuple[str, str]],
) -> None:
    seen = await _dispatch(monkeypatch, "blocked_mtf_unread")
    assert len(sent) == 1 and "BTC/USDT SHORT" in sent[0][1]
    assert seen.recorded == ["blocked_mtf_unread"]


@pytest.mark.parametrize("outcome", [
    "sent_telegram", "blocked_mtf_low_agreement", "blocked_entry_quality",
])
async def test_no_other_outcome_alerts(
    monkeypatch: pytest.MonkeyPatch, sent: list[tuple[str, str]], outcome: str,
) -> None:
    await _dispatch(monkeypatch, outcome)
    assert sent == []


async def test_an_alert_that_raises_costs_neither_the_log_row_nor_the_loop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    async def boom(*_: Any, **__: Any) -> bool:
        raise RuntimeError("telegram is down")

    monkeypatch.setattr(alert, "alert_admin", boom)
    seen = await _dispatch(monkeypatch, "blocked_mtf_unread")
    assert seen.recorded == ["blocked_mtf_unread"]
    assert "dispatch_if_eligible failed" not in caplog.text


async def test_the_decision_log_knows_which_timeframes_were_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without it the log would call an undecided trend a weak one."""
    seen = await _dispatch(monkeypatch, "blocked_mtf_unread",
                           mtf_directions_json='{"1h": -1, "4h": -1}')
    assert seen.signals[0].mtf_unread == ("5m", "15m", "1d", "1w")


def test_a_proposal_built_from_a_prediction_expects_all_six() -> None:
    p = glue.proposal_from_prediction(
        symbol="BTC/USDT", timeframe="15m", pred_direction="SHORT",
        pred_confidence=0.5, layer_summary={}, inputs_hash="a" * 64,
        entry_price=100.0, stop_loss_price=104.0, take_profit_price=92.0,
    )
    assert p is not None and p.mtf_unread == TIMEFRAMES
