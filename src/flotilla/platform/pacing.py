"""A rate limiter for platform API calls: how many requests per second a client sends."""

from __future__ import annotations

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
