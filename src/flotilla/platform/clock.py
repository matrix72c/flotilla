"""The injected clock contract and its system implementation."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    """Injectable clock. The core reads time and waits only through it, so timing invariants test deterministically.

    The real implementation uses the system clock and `asyncio.sleep`; tests use a manually advanced one.
    """

    def now(self) -> datetime: ...

    def monotonic(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """Satisfies `Clock`. `now()` is aware UTC (used for expiry times sent to the platform)."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))
