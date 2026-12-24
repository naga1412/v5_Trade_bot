"""A page the healer raises has to reach someone, or be tried again.

Two ways it used to vanish without a trace: Telegram refusing it, and the
detector itself crashing, which the heartbeat recorded as "found nothing".
"""
from __future__ import annotations

import pytest

from app.healer import runner
from app.healer.findings import HealerFinding


@pytest.fixture
def healer(monkeypatch):
    """The runner with one scripted detector and a Telegram that can be down."""

    class Healer:
        telegram_up = True
        delivered: list[str] = []
        levels: list[str] = []

        def finds(self, *script) -> None:
            """Each tick's result: a message to page (critical unless given as
            (severity, message)), None, or an exception."""
            todo = list(script)

            async def detect(_sf):
                r = todo.pop(0)
                if isinstance(r, Exception):
                    raise r
                if r is None:
                    return []
                severity, text = r if isinstance(r, tuple) else ("critical", r)
                return [HealerFinding("x", severity, text)]

            monkeypatch.setattr(runner, "_DETECTORS", (("X", detect),))

        async def tick(self):
            return await runner.run_one_tick(None)

    h = Healer()
    h.delivered, h.levels = [], []

    async def alert(message: str, *, level: str = "warning") -> bool:
        if h.telegram_up:
            h.delivered.append(message)
            h.levels.append(level)
        return h.telegram_up

    async def record(*a, **k) -> None: ...

    monkeypatch.setattr(runner, "alert_admin", alert)
    monkeypatch.setattr(runner, "record_finding", record)
    runner.reset_for_tests()
    yield h
    runner.reset_for_tests()


@pytest.mark.asyncio
async def test_a_page_telegram_refused_is_sent_on_the_next_tick(healer):
    healer.finds("pool is dead", None)
    healer.telegram_up = False
    await healer.tick()
    healer.telegram_up = True
    await healer.tick()
    assert healer.delivered == ["[HEALER] x: pool is dead"]


@pytest.mark.asyncio
async def test_a_delivered_page_is_sent_once(healer):
    healer.finds("pool is dead", None, None)
    for _ in range(3):
        await healer.tick()
    assert len(healer.delivered) == 1


@pytest.mark.asyncio
async def test_refused_pages_arrive_in_order(healer):
    healer.finds("first", "second", None)
    healer.telegram_up = False
    await healer.tick()
    await healer.tick()
    healer.telegram_up = True
    await healer.tick()
    assert [m[-6:] for m in healer.delivered] == [" first", "second"]


@pytest.mark.asyncio
async def test_a_page_that_is_always_refused_does_not_block_the_rest(healer, monkeypatch):
    healer.finds("poison", "pool is dead")
    working = runner.alert_admin

    async def refuses_one(message: str, *, level: str = "warning") -> bool:
        return False if "poison" in message else await working(message, level=level)

    monkeypatch.setattr(runner, "alert_admin", refuses_one)
    await healer.tick()
    await healer.tick()
    assert healer.delivered == ["[HEALER] x: pool is dead"]


@pytest.mark.asyncio
async def test_a_page_too_long_for_telegram_is_cut_not_refused(healer):
    """Telegram rejects anything over 4,096 characters, every time."""
    healer.finds("y" * 9000)
    await healer.tick()
    assert len(healer.delivered[0]) == 4000


@pytest.mark.asyncio
async def test_when_telegram_is_down_a_tick_gives_up_quickly(healer, monkeypatch):
    """Each try can wait out a 10s timeout, and the tick must go on."""
    tries = []

    async def down(message: str, *, level: str = "warning") -> bool:
        tries.append(message)
        return False

    monkeypatch.setattr(runner, "alert_admin", down)
    runner._undelivered.extend(("critical", f"page {n}") for n in range(15))
    healer.finds(None)
    await healer.tick()
    assert len(tries) == 2


@pytest.mark.asyncio
async def test_an_alert_that_raises_counts_as_refused(healer, monkeypatch):
    healer.finds("pool is dead", None)
    working = runner.alert_admin

    async def broken(*a, **k):
        raise RuntimeError("no route")

    monkeypatch.setattr(runner, "alert_admin", broken)
    await healer.tick()
    monkeypatch.setattr(runner, "alert_admin", working)
    await healer.tick()
    assert len(healer.delivered) == 1


@pytest.mark.asyncio
async def test_a_check_that_keeps_crashing_is_itself_an_alarm(healer):
    healer.finds(*[ValueError("bad column")] * 3)
    await healer.tick()
    assert healer.delivered == []  # once may be a blip
    await healer.tick()
    await healer.tick()
    assert len(healer.delivered) == 1
    assert "X" in healer.delivered[0] and "bad column" in healer.delivered[0]


@pytest.mark.asyncio
async def test_crashes_that_are_not_in_a_row_are_not_an_alarm(healer):
    healer.finds(ValueError("a"), None, ValueError("b"), None)
    for _ in range(4):
        await healer.tick()
    assert healer.delivered == []


@pytest.mark.asyncio
async def test_a_check_still_crashing_six_hours_later_says_so_again(healer):
    healer.finds(*[ValueError("bad column")] * 74)
    at = []
    for n in range(1, 75):
        await healer.tick()
        if len(healer.delivered) > len(at):
            at.append(n)
    assert at == [2, 74]


@pytest.mark.asyncio
async def test_the_heartbeat_does_not_show_a_crash_as_found_nothing(healer):
    healer.finds(ValueError("bad column"))
    assert await healer.tick() == {"X": -1}


@pytest.mark.asyncio
async def test_a_warning_reaches_the_operator_as_a_warning(healer):
    """Warnings were written to the database and sent to nobody."""
    healer.finds(("warning", "57 of 58 pairs stale"))
    await healer.tick()
    assert healer.delivered == ["[HEALER] x: 57 of 58 pairs stale"]
    assert healer.levels == ["warning"]


@pytest.mark.asyncio
async def test_a_note_is_not_sent(healer):
    healer.finds(("info", "new column"))
    await healer.tick()
    assert healer.delivered == []
