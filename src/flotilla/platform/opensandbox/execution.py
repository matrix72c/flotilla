"""Execution on the OpenSandbox backend: commands and background processes through an instance's execd."""

from __future__ import annotations

from flotilla.platform.base import (
    ExecAttempt,
    ExecOutcomeUnknown,
    ExecResult,
    InstanceHandle,
    ProcessSpec,
    ProcessStatus,
)
from flotilla.platform.clock import SystemClock
from flotilla.platform.opensandbox.base import _State
from flotilla.platform.toolkit import confirm_stopped


class Execution(_State):
    async def exec(
        self, handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None
    ) -> ExecResult:
        await self._tool(handle.iid)
        execd = await self._execd_of(handle.iid, workload=attempt is not None)
        return await execd.exec(proc, attempt=attempt)

    async def spawn(self, handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None) -> str:
        await self._tool(handle.iid)
        execd = await self._execd_of(handle.iid, workload=attempt is not None)
        return await execd.start_process(proc, attempt=attempt)

    async def status(self, handle: InstanceHandle, pid: str) -> ProcessStatus:
        return await (await self._execd_of(handle.iid, wait=False)).process_status(pid)

    async def output(self, handle: InstanceHandle, pid: str, *, nbytes: int) -> bytes:
        return await (await self._execd_of(handle.iid, wait=False)).process_logs(pid, nbytes=nbytes)

    async def stop_process(self, handle: InstanceHandle, pid: str, *, timeout: float) -> None:
        """execd's interrupt, confirmed by its status record (execd ends the command's process group)."""
        execd = await self._execd_of(handle.iid, wait=False)
        if not await confirm_stopped(SystemClock(), pid, execd.interrupt, execd.process_status, timeout):
            raise ExecOutcomeUnknown(
                f"command {pid} could not be confirmed stopped within {timeout:.0f}s", command_id=pid
            )
