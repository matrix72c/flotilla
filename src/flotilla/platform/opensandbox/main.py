"""The main process on the OpenSandbox backend: a background execd command started after the instance runs.

An OpenSandbox sandbox's own entrypoint must be the platform's (execd starts inside it), so the instance is created
with a placeholder that keeps it running and the service's main process is started through execd once files are in
place. Its record lives here, by instance; `state` reports what execd knows of it.
"""

from __future__ import annotations

import asyncio

from flotilla.platform.base import ExecOutcomeUnknown, InstanceHandle, MainState, Platform, ProcessSpec, SharedVolume
from flotilla.platform.clock import SystemClock
from flotilla.platform.opensandbox.base import _State, _Unit
from flotilla.platform.toolkit import SandboxRoot, confirm_stopped

#: The sandbox's own process while the service's main process is not running: the image's `sleep`, the one tool the
#: platform injects into images that ship no coreutils (it does not inject `tail`).
PLACEHOLDER_ENTRYPOINT = ("sleep", "infinity")


class MainProcesses(_State):
    async def start(self, handle: InstanceHandle) -> None:
        unit = await self._unit_of(handle.iid)
        await asyncio.gather(*(self._grant(handle, unit, volume) for volume in unit.mounts if volume.writers))
        main = unit.main
        if main is None:
            return
        platform: Platform = self  # type: ignore[assignment]  # the parts are one object (OpenSandboxPlatform)
        root = SandboxRoot(platform, handle, "/", label=f"instance {handle.iid}", busybox=True)
        if main.cwd != "/":
            # Docker makes a missing working directory before the entrypoint starts; execd refuses one.
            await root.execute(("mkdir", "-p", "-m", "755", "--", main.cwd), timeout_s=60.0)
        proc = ProcessSpec(argv=main.argv, uid=main.uid, gid=main.gid, cwd=main.cwd, env=main.env, timeout_s=None)
        await self._tool(handle.iid)
        execd = await self._execd_of(handle.iid)
        self._main_pids[handle.iid] = await execd.start_process(proc)

    async def _grant(self, handle: InstanceHandle, unit: _Unit, volume: SharedVolume) -> None:
        """Make a volume writable by every identity that writes it, before this instance's main process starts.

        One writer on an instance whose create declared it as the mount directory's owner needs nothing (content
        seeded into the volume was written as that writer). One writer otherwise owns the mount directory. Several
        writers, or a privileged runtime (whose root is not the storage owner), get the directory owned by the first
        and everything in it opened to every identity. Each is done once per volume, by the first instance to start
        that needs it, as root through the instance's own BusyBox.
        """
        shared = len(volume.writers) > 1 or unit.privileged
        if not shared and unit.declared:
            return
        how = "open" if shared else "own"
        grant = (volume.root, volume.key, how)
        async with self._grant_locks.setdefault(grant, asyncio.Lock()):
            users = self._granted.get(grant)
            if users is not None:
                users.add(handle.iid)
                return
            platform: Platform = self  # type: ignore[assignment]  # the parts are one object (OpenSandboxPlatform)
            root = SandboxRoot(platform, handle, "/", label=f"instance {handle.iid}", busybox=True)
            key = volume.mount_path.lstrip("/")
            uid, gid = min(volume.writers)
            await root.chown(key, uid, gid)
            if shared:
                await root.open_permissions(key)
            self._granted[grant] = {handle.iid}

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
        is not sent (`Capabilities.stop_signal` is False). A stop execd cannot confirm raises `ExecOutcomeUnknown`."""
        main = (await self._unit_of(handle.iid)).main
        pid = self._main_pids.get(handle.iid)
        if main is None or pid is None:
            return
        execd = await self._execd_of(handle.iid, wait=False)
        stopped = await confirm_stopped(SystemClock(), pid, execd.interrupt, execd.process_status, main.stop_grace_s)
        if not stopped:
            raise ExecOutcomeUnknown(
                f"main process {pid} could not be confirmed stopped within {main.stop_grace_s:.0f}s", command_id=pid
            )
