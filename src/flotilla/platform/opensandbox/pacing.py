"""The pace of this backend's own API calls: creates, deletions and commands."""

from __future__ import annotations

import asyncio

from flotilla.platform.base import Clock
from flotilla.platform.pacing import RateLimiter


class Gated:
    """A backend-side limit on how often and how many at once requests of one kind are sent.

    The rate is a pace for the whole process; the concurrency covers requests in flight. A caller waiting here is
    waiting for this backend's own client, not for a slot the runtime hands out.
    """

    def __init__(self, clock: Clock, rate: float | None, concurrency: int) -> None:
        self._slots = asyncio.Semaphore(concurrency)
        self._rate = None if rate is None else RateLimiter(clock, rate)

    async def acquire(self) -> None:
        await self._slots.acquire()
        try:
            if self._rate is not None:
                await self._rate.acquire()
        except BaseException:
            self._slots.release()
            raise

    def release(self) -> None:
        self._slots.release()
