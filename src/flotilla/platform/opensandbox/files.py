"""Files on the OpenSandbox backend: directories and files through execd's file interface, no command run."""

from __future__ import annotations

from flotilla.platform.base import InstanceHandle
from flotilla.platform.opensandbox.base import _State


class Files(_State):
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
        return await (await self._execd_of(handle.iid)).read_file(path)
