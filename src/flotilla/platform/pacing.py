"""Pacing for platform API calls: how many requests per second, and how many at once, a backend sends."""

from __future__ import annotations

import asyncio

from flotilla.platform.base import Clock


class RateLimiter:
    """First-come-first-served rate limiter admitting `rate` per second with bursts of `burst`.

    A caller waits until the limiter's next free moment and then takes it. Nothing is reserved in advance, so a
    caller that stops waiting costs the others nothing, and two admits are never closer than `1 / rate`.
    """

    def __init__(self, clock: Clock, rate: float, *, burst: int = 1) -> None:
        if rate <= 0 or burst < 1:
            raise ValueError("rate must be > 0 and burst must be >= 1")
        self._clock = clock
        self._interval = 1.0 / rate
        self._slack = (burst - 1) * self._interval
        self._next = float("-inf")

    async def acquire(self) -> None:
        while (left := self._next - self._clock.monotonic()) > 0:
            await self._clock.sleep(left)
        self._next = max(self._next, self._clock.monotonic() - self._slack) + self._interval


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
