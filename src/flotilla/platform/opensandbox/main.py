"""The main process on the OpenSandbox backend: a background execd command started after the instance runs.

An OpenSandbox sandbox's own entrypoint must be the platform's (execd starts inside it), so the instance is created
with a placeholder that keeps it running and the service's main process is started through execd once files are in
place. Its record lives here, by instance; `state` reports what execd knows of it.
"""

from __future__ import annotations

import logging

from flotilla.platform.base import InstanceHandle, MainState, ProcessSpec
from flotilla.platform.clock import SystemClock
from flotilla.platform.execution import confirm_stopped
from flotilla.platform.opensandbox.base import _State

log = logging.getLogger(__name__)

#: The sandbox's own process while the service's main process is not running: the image's `tail`.
PLACEHOLDER_ENTRYPOINT = ("tail", "-f", "/dev/null")


class MainProcesses(_State):
    async def start(self, handle: InstanceHandle) -> None:
        main = (await self._unit_of(handle.iid)).main
        if main is None:
            return
        proc = ProcessSpec(argv=main.argv, uid=main.uid, gid=main.gid, cwd=main.cwd, env=main.env, timeout_s=None)
        await self._tool(handle.iid)
        execd = await self._execd_of(handle.iid)
        self._main_pids[handle.iid] = await execd.start_process(proc)

    async def state(self, handle: InstanceHandle) -> MainState:
        if (await self._unit_of(handle.iid)).main is None:
            return MainState("running")
        pid = self._main_pids.get(handle.iid)
        if pid is None:
            return MainState("created")
        status = await (await self._execd_of(handle.iid, wait=False)).process_status(pid)
        if not status.found:
            return MainState("gone", reason=f"execd has no record of main process {pid} (it may have restarted)")
        if status.running:
            return MainState("running")
        return MainState("exited", status.exit_code, status.error)

    async def logs(self, handle: InstanceHandle, *, nbytes: int) -> bytes:
        pid = self._main_pids.get(handle.iid)
        if pid is None:
            return b""
        return await (await self._execd_of(handle.iid, wait=False)).process_logs(pid, nbytes=nbytes)

    async def stop(self, handle: InstanceHandle) -> None:
        """execd's interrupt, confirmed within the grace period. execd chooses the signal itself, so `stop_signal`
        is not sent (`Capabilities.stop_signal` is False); an instance that does not stop is deleted next."""
        main = (await self._unit_of(handle.iid)).main
        pid = self._main_pids.get(handle.iid)
        if main is None or pid is None:
            return
        execd = await self._execd_of(handle.iid, wait=False)
        stopped = await confirm_stopped(SystemClock(), pid, execd.interrupt, execd.process_status, main.stop_grace_s)
        if not stopped:
            log.warning(
                "instance %s: main process %s not confirmed stopped within %.0fs", handle.iid, pid, main.stop_grace_s
            )
