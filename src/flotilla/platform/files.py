"""The file boundary of a backend: each instance's `FileRoot`, and the plain file interface below it."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from flotilla.models.platform import InstanceHandle
from flotilla.platform.fileroot import FileRoot


@runtime_checkable
class Files(Protocol):
    """Each instance's files. See `docs/Writing_a_Backend.md`.

    `files(handle)` is what the core, the runtime and the flow use. `make_dir`, `write_file` and `read_file` are the
    plain file interface an "exec + files" backend builds its `FileRoot` on (`flotilla.platform.toolkit`); above the
    platform only volume preparation still calls them, until storage is its own layer.
    """

    def files(self, handle: InstanceHandle) -> FileRoot:
        """The instance's filesystem as a `FileRoot` rooted at `/`, usable once the instance runs."""
        ...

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
