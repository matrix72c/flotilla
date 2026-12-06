"""Execution on the OpenSandbox backend: commands, background processes and liveness through an instance's execd."""

from __future__ import annotations

from flotilla.platform.base import ExecAttempt, ExecResult, InstanceHandle, ProcessSpec, ProcessStatus
from flotilla.platform.opensandbox.base import _State


class Execution(_State):
    async def exec(
        self, handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None
    ) -> ExecResult:
        await self._tool(handle.iid)
        execd = await self._execd_of(handle.iid, workload=attempt is not None)
        return await execd.exec(proc, attempt=attempt)

    async def interrupt(self, handle: InstanceHandle, pid: str) -> None:
        await (await self._execd_of(handle.iid, wait=False)).interrupt(pid)

    async def start_process(
        self, handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None
    ) -> str:
        await self._tool(handle.iid)
        execd = await self._execd_of(handle.iid, workload=attempt is not None)
        return await execd.start_process(proc, attempt=attempt)

    async def process_status(self, handle: InstanceHandle, pid: str) -> ProcessStatus:
        return await (await self._execd_of(handle.iid, wait=False)).process_status(pid)

    async def process_logs(self, handle: InstanceHandle, pid: str, *, nbytes: int) -> bytes:
        return await (await self._execd_of(handle.iid, wait=False)).process_logs(pid, nbytes=nbytes)

    async def ping(self, handle: InstanceHandle) -> None:
        await (await self._execd_of(handle.iid, wait=False)).ping()
