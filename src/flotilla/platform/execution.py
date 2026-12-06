"""The execution boundary of a backend: commands and background processes other than an instance's main one."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from flotilla.models.platform import (
    ExecAttempt,
    ExecResult,
    InstanceHandle,
    ProcessSpec,
    ProcessStatus,
)


@runtime_checkable
class Execution(Protocol):
    """Commands in a running instance: healthchecks, collect hooks, task scripts, an Actor's agent. See
    `docs/Writing_a_Backend.md` for the contract."""

    async def exec(
        self, handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None
    ) -> ExecResult:
        """Foreground exec: return exit code and output; past `proc.timeout_s` kill it and return `timed_out=True`."""
        ...

    async def spawn(self, handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None) -> str:
        """Start a background process and return its process ID."""
        ...

    async def status(self, handle: InstanceHandle, pid: str) -> ProcessStatus:
        """The background process as it stands; `found=False` when the backend lost its record."""
        ...

    async def output(self, handle: InstanceHandle, pid: str, *, nbytes: int) -> bytes:
        """Tail of a background process's combined output, at most `nbytes` bytes.

        Diagnostics only: the caller treats a failed read as no output and never masks the original error with it.
        """
        ...

    async def stop_process(self, handle: InstanceHandle, pid: str, *, timeout: float) -> None:
        """Stop the process and everything it started, and return once it is confirmed exited. A stop that cannot
        be confirmed within `timeout` raises `ExecOutcomeUnknown`; the core then gives the environment up."""
        ...
