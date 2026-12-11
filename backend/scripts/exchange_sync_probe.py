"""READ-ONLY: ask every registered exchange for its list, as the nightly sync does."""
import asyncio

from app.data.adapters import aclose_all, get_adapter, list_registered


async def main() -> None:
    for name in list_registered():
        try:
            rows = await get_adapter(name).list_symbols()
            print(f"{name}: ok, {len(rows)} symbols")
        except Exception as e:  # noqa: BLE001
            print(f"{name}: FAILED {type(e).__name__}: {str(e)[:400]}")
    await aclose_all()


asyncio.run(main())
