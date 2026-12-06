"""Files on the OpenSandbox backend: execd's file interface, and BusyBox commands for the rest of `FileRoot`."""

from __future__ import annotations

from flotilla.platform.base import FileRoot, InstanceHandle, Platform
from flotilla.platform.opensandbox.base import _State
from flotilla.platform.opensandbox.execd import SYSTEM_FILES
from flotilla.platform.toolkit import InstanceRoot


class Files(_State):
    def files(self, handle: InstanceHandle) -> FileRoot:
        platform: Platform = self  # type: ignore[assignment]  # the parts are one object (OpenSandboxPlatform)
        return InstanceRoot(platform, handle, limit=self.caps.max_transfer_bytes)

    async def make_dir(self, handle: InstanceHandle, path: str, *, mode: int, uid: int, gid: int) -> None:
        execd = await self._execd_of(handle.iid)
        await execd.make_dir(path, mode=mode, uid=uid, gid=gid)

    async def write_file(
        self,
        handle: InstanceHandle,
        path: str,
        data: bytes,
        *,
        mode: int,
        uid: int,
        gid: int,
    ) -> None:
        execd = await self._execd_of(handle.iid)
        await execd.write_file(path, data, mode=mode, uid=uid, gid=gid)

    async def read_file(self, handle: InstanceHandle, path: str) -> bytes:
        if path in SYSTEM_FILES:
            await self._tool(handle.iid)  # read with BusyBox's base64, which may not be written in yet
        return await (await self._execd_of(handle.iid)).read_file(path)
