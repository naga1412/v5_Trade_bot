"""PR9 alert_routing — Telegram > SMTP > log precedence tests."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.ops import alert_routing


@pytest.mark.asyncio
async def test_critical_routes_to_telegram_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critical + Telegram configured → Telegram sends; SMTP NOT called."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")

    smtp_mock = AsyncMock(return_value=True)
    with patch(
        "app.ops.alert_routing._send_telegram",
        new=AsyncMock(return_value=True),
    ) as tg_mock, patch(
        "app.ops.alerts.alert_admin", new=smtp_mock,
    ):
        result = await alert_routing.alert_admin(
            "worker silent", level="critical",
        )
    assert result is True
    tg_mock.assert_awaited_once()
    smtp_mock.assert_not_called()


@pytest.mark.asyncio
async def test_critical_falls_through_to_smtp_when_telegram_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critical + Telegram configured but call fails → SMTP attempt."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")

    with patch(
        "app.ops.alert_routing._send_telegram",
        new=AsyncMock(return_value=False),
    ), patch(
        "app.ops.alerts.alert_admin", new=AsyncMock(return_value=True),
    ) as smtp_mock:
        result = await alert_routing.alert_admin(
            "worker silent", level="critical",
        )
    assert result is True
    smtp_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_critical_falls_to_log_when_both_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No Telegram + no SMTP → returns False but log still emits."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    with patch(
        "app.ops.alerts.alert_admin",
        new=AsyncMock(return_value=False),
    ) as smtp_mock:
        result = await alert_routing.alert_admin(
            "worker silent", level="critical",
        )
    assert result is False
    # SMTP path still attempted even if no Telegram config
    smtp_mock.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("level", ["critical", "warning", "a typo"])
async def test_everything_but_info_reaches_the_phone(
    monkeypatch: pytest.MonkeyPatch, level: str,
) -> None:
    """Email was never set up, so "warning" used to reach nobody."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    tg = AsyncMock(return_value=True)
    with patch("app.ops.alert_routing._send_telegram", new=tg):
        assert await alert_routing.alert_admin("pool is dead", level=level)
    assert tg.await_args.args[2] == f"[{level.upper()}] pool is dead"


@pytest.mark.asyncio
async def test_info_stays_in_the_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    tg, smtp = AsyncMock(return_value=True), AsyncMock(return_value=True)
    with patch("app.ops.alert_routing._send_telegram", new=tg), patch(
        "app.ops.alerts.alert_admin", new=smtp,
    ):
        assert await alert_routing.alert_admin("all well", level="info") is False
    tg.assert_not_called()
    smtp.assert_not_called()


@pytest.mark.asyncio
async def test_partial_telegram_config_falls_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only TELEGRAM_BOT_TOKEN set (no chat_id) → Telegram skipped."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    tg_mock = AsyncMock(return_value=True)
    with patch(
        "app.ops.alert_routing._send_telegram", new=tg_mock,
    ), patch(
        "app.ops.alerts.alert_admin", new=AsyncMock(return_value=True),
    ) as smtp_mock:
        result = await alert_routing.alert_admin(
            "test", level="critical",
        )
    tg_mock.assert_not_called()
    smtp_mock.assert_awaited_once()
    assert result is True


@pytest.mark.asyncio
async def test_smtp_exception_does_not_propagate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If SMTP path raises, alert_admin returns False — never bubbles."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)

    with patch(
        "app.ops.alerts.alert_admin",
        new=AsyncMock(side_effect=RuntimeError("smtp boom")),
    ):
        result = await alert_routing.alert_admin("test", level="critical")
    assert result is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [b"", b"<html>", b"[]", b'{"ok":true}', b'{"ok":true,"result":7}'],
)
async def test_a_message_telegram_took_counts_as_sent_whatever_its_reply_says(
    body: bytes, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raising after a 200 would send the same message again every tick."""
    real = httpx.AsyncClient
    monkeypatch.setattr(
        alert_routing.httpx, "AsyncClient",
        lambda **k: real(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=body),
        )),
    )
    assert await alert_routing._send_telegram("t", "1", "hello") is True
