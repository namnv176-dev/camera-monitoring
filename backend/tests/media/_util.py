import asyncio
from collections.abc import Callable


async def eventually(predicate: Callable[[], bool], limit_s: float = 2.0, interval_s: float = 0.005) -> None:
    """Poll until predicate() is true.

    Polling (not an asyncio.Event) on purpose: the effects under test happen on other threads (GLib,
    streaming) that have no awaitable to hook into.
    """
    async with asyncio.timeout(limit_s):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(interval_s)
