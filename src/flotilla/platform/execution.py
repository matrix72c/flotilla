"""The execution boundary of a backend: commands, processes and liveness; bounded confirmation a command stopped."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Protocol, runtime_checkable

from flotilla.models.platform import (
    ExecAttempt,
    ExecResult,
    FlotillaError,
    InstanceHandle,
    ProcessSpec,
    ProcessStatus,
)
from flotilla.platform.clock import Clock


@runtime_checkable
class Execution(Protocol):
    """Commands, background processes and liveness. See `docs/Writing_a_Backend.md` for the contract."""

    async def exec(
        self, handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None
    ) -> ExecResult:
        """Foreground exec: return exit code and output; past `proc.timeout_s` kill it and return `timed_out=True`."""
        ...

    async def start_process(
        self, handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None
    ) -> str:
        """Start a background process and return its process ID."""
        ...

    async def interrupt(self, handle: InstanceHandle, pid: str) -> None:
        """Signal this exact command. Caller must confirm termination using process_status."""
        ...

    async def process_status(self, handle: InstanceHandle, pid: str) -> ProcessStatus:
        """Query background process status; return `found=False` when not found."""
        ...

    async def process_logs(self, handle: InstanceHandle, pid: str, *, nbytes: int) -> bytes:
        """Tail of a background process's combined output, at most `nbytes` bytes.

        Diagnostics only: the caller treats a failed read as no logs and never masks the original
        error with it. Backends map their own log storage onto this interface (execd's byte-offset
        cursor, another backend's line cursor).
        """
        ...

    async def ping(self, handle: InstanceHandle) -> None:
        """Liveness: return as soon as the instance's daemon answers, raise `FlotillaError` when it does not.

        Never wait for the daemon to come up: readiness before the first request is the backend's own concern.
        """
        ...


async def confirm_stopped(
    clock: Clock,
    command_id: str | None,
    interrupt: Callable[[str], Awaitable[None]],
    status: Callable[[str], Awaitable[ProcessStatus]],
    timeout: float,
) -> bool:
    if command_id is None:
        return False

    async def confirm() -> bool:
        # Interrupt can race with normal exit; the status record is authoritative.
        with suppress(FlotillaError):
            await interrupt(command_id)
        while True:
            result = await status(command_id)
            if not result.found:
                return False
            if not result.running:
                return True
            await clock.sleep(0.1)

    work = asyncio.create_task(confirm())
    timer = asyncio.create_task(clock.sleep(timeout))
    try:
        await asyncio.wait({work, timer}, return_when=asyncio.FIRST_COMPLETED)
        return work.done() and work.result()
    except FlotillaError:
        return False
    finally:
        work.cancel()
        timer.cancel()
        await asyncio.gather(work, timer, return_exceptions=True)
