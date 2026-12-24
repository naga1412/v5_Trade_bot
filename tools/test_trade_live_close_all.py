"""Emergency LIVE close-all on Binance Futures: every open position.

Run through the ops-debug ``test-trade-live-close-all`` probe. HARD-CODED
``use_testnet=False``: this only touches LIVE Binance.

It closes EVERY open position on the account, whatever the pair, including
any opened by hand. Until 2026-12-12 it covered BTCUSDT and ETHUSDT only,
while the live lane trades about 50 pairs, and it ended
``return 0 if closed >= 0``, which is always 0. So it could neither reach
most positions nor say that it had failed.

Success is the goal state, read back: after closing, the account is listed
again and must have nothing open. Exit 0 only then. Exit 1, with a line
beginning FAILED, if anything is still open or either listing could not be
read. A refused close is printed either way.

``--drill`` runs the same close_all against made-up positions on three pairs
(one beyond BTC and ETH) with one close refused, and must exit 1.
``--drill-pass`` is the same with every close accepted, and must exit 0.
Neither builds a Binance client or reads the vault.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

for _candidate in (
    Path(__file__).resolve().parent.parent / "backend",
    Path("/app"),
):
    if (_candidate / "app").is_dir():
        sys.path.insert(0, str(_candidate))
        break

from app.exchanges.binance_live import (  # noqa: E402
    BinanceLiveError,
    OrderResult,
    PositionState,
)


class Exchange(Protocol):
    async def list_open_positions(self) -> list[PositionState]: ...
    async def close_position(self, *, symbol: str) -> OrderResult: ...


Out = Callable[[str], Any]


async def close_all(client: Exchange, out: Out = print) -> int:
    """Close every open position; 0 only if none is open afterwards."""
    try:
        before = await client.list_open_positions()
    except BinanceLiveError as e:
        out(f"FAILED: could not list open positions: {e}")
        return 1
    out(f"open before: {len(before)}: {', '.join(p.symbol for p in before) or '-'}")

    refused: list[str] = []
    for p in before:
        try:
            r = await client.close_position(symbol=p.symbol)
        except BinanceLiveError as e:
            out(f"{p.symbol}: close REFUSED: {e}")
            refused.append(p.symbol)
            continue
        out(f"{p.symbol}: close sent, qty={r.qty} @ {r.avg_fill_price} order={r.binance_order_id}")

    try:
        after = await client.list_open_positions()
    except BinanceLiveError as e:
        out(f"FAILED: could not read back the account after closing: {e}")
        return 1
    if after:
        out(f"FAILED: {len(after)} still open: {', '.join(p.symbol for p in after)}")
        if refused:
            out(f"close refused: {', '.join(refused)}")
        return 1
    if refused:
        # close_position refuses a position that closed in between (its TP
        # hit). Nothing is open, which is the goal; say what happened.
        out(f"note: close refused on {', '.join(refused)}, but the account reads back flat")
    out(f"OK: {len(before)} closed, 0 still open")
    return 0


class _DrillExchange:
    """Made-up positions in memory. Nothing here can reach Binance."""

    SYMBOLS = ("BTCUSDT", "SOLUSDT", "PUMPUSDT")

    def __init__(self, *, refuse: str | None) -> None:
        self.open = {
            s: PositionState(
                symbol=s, position_amt=1.0, entry_price=1.0, leverage=5,
                liquidation_price=0.5, unrealized_pnl=0.0, mark_price=1.0,
            )
            for s in self.SYMBOLS
        }
        self.refuse = refuse

    async def list_open_positions(self) -> list[PositionState]:
        return list(self.open.values())

    async def close_position(self, *, symbol: str) -> OrderResult:
        if symbol == self.refuse:
            raise BinanceLiveError(f"close_position({symbol}) 400: DRILL refusal")
        self.open.pop(symbol)
        return OrderResult(
            binance_order_id="drill", symbol=symbol, side="SELL", qty=1.0,
            avg_fill_price=1.0, status="FILLED", raw={},
        )


async def drill(*, fail: bool, out: Out = print) -> int:
    """close_all on made-up positions. Checks it got what it set up first."""
    ex = _DrillExchange(refuse="PUMPUSDT" if fail else None)
    got = await ex.list_open_positions()
    if [p.symbol for p in got] != list(_DrillExchange.SYMBOLS):
        out(f"DRILL precondition FAILED: expected {_DrillExchange.SYMBOLS}, got {got}")
        return 2
    out(f"DRILL precondition ok: 3 open ({', '.join(_DrillExchange.SYMBOLS)})")
    return await close_all(ex, out)


async def main(argv: list[str]) -> int:
    if "--drill" in argv:
        return await drill(fail=True)
    if "--drill-pass" in argv:
        return await drill(fail=False)

    import os

    from app.config import get_settings
    from app.exchanges.binance_live import BinanceLiveClient
    from app.trading.execution.glue import initialize_vault_cache, vault_keys

    settings = get_settings()
    secrets_path = Path(
        os.environ.get("VAULT_SECRETS_PATH", "/app/secrets.enc"),
    )
    if not initialize_vault_cache(
        passphrase=settings.master_passphrase, secrets_path=secrets_path,
    ):
        print("FAILED: vault init", file=sys.stderr)
        return 1
    keys = vault_keys()
    if keys is None:
        print("FAILED: vault_keys()=None", file=sys.stderr)
        return 1

    print("=== LIVE close-all: every open position ===")
    client = BinanceLiveClient(
        api_key=keys.binance_api_key,
        api_secret=keys.binance_api_secret,
        use_testnet=False,  # HARD-CODED LIVE
    )
    try:
        return await close_all(client)
    finally:
        await client.aclose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
