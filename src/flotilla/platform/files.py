"""The file boundary of a backend: directories and files through the platform's file interface."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from flotilla.models.platform import InstanceHandle


@runtime_checkable
class Files(Protocol):
    """Directories and files without running a command. See `docs/Writing_a_Backend.md`."""

    async def make_dir(self, handle: InstanceHandle, path: str, *, mode: int, uid: int, gid: int) -> None:
        """Create directory `path` with any missing parents, owned by `uid:gid` with `mode`, through the file
        interface: no command runs, so it works before the instance has any tools."""
        ...

    async def write_file(
        self,
        handle: InstanceHandle,
        path: str,
        data: bytes,
        *,
        mode: int,
        uid: int,
        gid: int,
    ) -> None: ...

    async def read_file(self, handle: InstanceHandle, path: str) -> bytes: ...
