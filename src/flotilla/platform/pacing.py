"""Pacing for platform API calls: how many requests per second, and how many at once, a backend sends."""

from __future__ import annotations

import asyncio

from flotilla.platform.base import Clock


class RateLimiter:
    """First-come-first-served rate limiter admitting `rate` per second with bursts of `burst`.

    Each `acquire` reserves a time slot and waits until it; cancelled reservations are not returned (later
    callers are only slightly delayed, the rate is never exceeded).
    """

    def __init__(self, clock: Clock, rate: float, *, burst: int = 1) -> None:
        if rate <= 0 or burst < 1:
            raise ValueError("rate must be > 0 and burst must be >= 1")
        self._clock = clock
        self._interval = 1.0 / rate
        self._slack = (burst - 1) * self._interval
        self._next = float("-inf")

    async def acquire(self) -> None:
        now = self._clock.monotonic()
        slot = max(self._next, now - self._slack)
        self._next = slot + self._interval
        if slot > now:
            await self._clock.sleep(slot - now)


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
