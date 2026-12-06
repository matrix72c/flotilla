"""Storage reached only by the platform: each file operation runs in a temporary instance that mounts the storage
root (a storage sandbox), deleted as soon as the operation ends."""

from __future__ import annotations

import builtins
import logging
import posixpath
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from flotilla.platform.base import (
    Clock,
    ErrorCategory,
    ExternalPolicy,
    FileStat,
    FlotillaError,
    InstanceSpec,
    InstanceStatus,
    Platform,
    Resources,
    SharedVolume,
)
from flotilla.platform.toolkit import SandboxRoot

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SandboxSettings:
    """Image and limits of the storage sandboxes (`[storage.sandbox]`)."""

    image: str  # small flotilla-provided image (repo@sha256:...) with mkdir, rm, ls, chown, chmod and tar
    # A sandbox runs nothing but its resident command; tools the backend's per-exec wrapper needs (OpenSandbox:
    # `env -i`) must also be in the image at the unit path (`/.flotilla/bin/busybox`).
    entrypoint: tuple[str, ...] = ("/bin/sleep", "2147483647")
    mount_path: str = "/flotilla-root"  # where the storage root is mounted inside the sandbox
    # 6Gi is the least a kata sandbox is opened with on the platform; at 512Mi one with a volume mounted never starts
    resources: Resources = field(default_factory=lambda: Resources(cpu="0.5", memory="6Gi"))
    ttl_s: int = 600  # platform TTL; a sandbox is deleted as soon as its operation ends
    start_timeout_s: float = 600.0  # create, then wait until running
    exec_timeout_s: float = 300.0  # per command

    def __post_init__(self) -> None:
        if self.ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        if not posixpath.isabs(self.mount_path):
            raise ValueError(f"mount_path must be absolute: {self.mount_path!r}")


class SandboxStorage:
    """A storage root the platform mounts and the host cannot reach.

    `labels` go on every storage sandbox (the caller's launch and role labels), so a sandbox left behind by a
    failed delete is found like any other instance of the launch; the TTL expires it otherwise.
    """

    mountable = True

    def __init__(
        self,
        name: str,
        platform: Platform,
        clock: Clock,
        settings: SandboxSettings | None,
        *,
        labels: Mapping[str, str],
        read_only: bool = False,
    ) -> None:
        self.name = name
        self.files = _SandboxFiles(self)
        self._platform = platform
        self._clock = clock
        self._settings = settings
        self._labels = dict(labels)
        self._read_only = read_only

    def mount(
        self, key: str, target: str, *, read_only: bool, writers: frozenset[tuple[int, int]] = frozenset()
    ) -> SharedVolume:
        if self._read_only and not read_only:
            raise ValueError(f"storage {self.name!r} is read-only")
        return SharedVolume(key=key, mount_path=target, read_only=read_only, root=self.name, writers=writers)

    @asynccontextmanager
    async def _sandbox(self) -> AsyncIterator[SandboxRoot]:
        settings = self._settings
        if settings is None or not settings.image:
            raise FlotillaError(
                f"storage {self.name!r} needs a storage sandbox image for file operations (storage.sandbox.image)",
                category=ErrorCategory.INVALID,
                retryable=False,
            )
        handle = await self._platform.create(
            InstanceSpec(
                image=settings.image,
                entrypoint=settings.entrypoint,
                labels=self._labels,
                timeout_seconds=settings.ttl_s,
                resources=settings.resources,
                mounts=(self.mount("", settings.mount_path, read_only=self._read_only),),
                external=ExternalPolicy(mode="none"),
            )
        )
        try:
            await self._running(handle.iid, settings.start_timeout_s)
            yield SandboxRoot(
                self._platform,
                handle,
                settings.mount_path,
                clock=self._clock,
                label="storage sandbox",
                timeout_s=settings.exec_timeout_s,
            )
        finally:
            try:
                await self._platform.delete(handle.iid)
            except FlotillaError as exc:
                log.warning("Deleting storage sandbox %s failed, leaving it to the platform TTL: %s", handle.iid, exc)

    async def _running(self, iid: str, timeout_s: float) -> None:
        """Poll until the sandbox runs; one that terminates, disappears or does not start in time fails the
        operation, retryably."""
        deadline = self._clock.monotonic() + timeout_s
        delay = 0.5
        while True:
            try:
                state = await self._platform.get(iid)
            except FlotillaError as exc:
                if exc.category is ErrorCategory.NOT_FOUND:
                    raise FlotillaError(
                        f"storage sandbox {iid} disappeared before running",
                        category=ErrorCategory.TRANSIENT,
                        retryable=True,
                    ) from exc
                if not exc.retryable:
                    raise
                state = None
            if state is not None and state.status is InstanceStatus.RUNNING:
                return
            if state is not None and state.status is InstanceStatus.TERMINAL:
                raise FlotillaError(
                    f"storage sandbox {iid} terminated before running: {state.reason or state.message or ''}",
                    category=ErrorCategory.TRANSIENT,
                    retryable=True,
                )
            if self._clock.monotonic() + delay > deadline:
                raise FlotillaError(
                    f"storage sandbox {iid} not running within {timeout_s}s",
                    category=ErrorCategory.CAPACITY,
                    retryable=True,
                )
            await self._clock.sleep(delay)
            delay = min(delay * 2, 5.0)

    async def _with[T](self, operation: Callable[[SandboxRoot], Awaitable[T]]) -> T:
        async with self._sandbox() as root:
            return await operation(root)


class _SandboxFiles:
    """`SandboxStorage.files`: every call is one storage sandbox."""

    def __init__(self, storage: SandboxStorage) -> None:
        self._storage = storage

    async def stat(self, key: str, *, follow: bool = False) -> FileStat | None:
        return await self._storage._with(lambda root: root.stat(key, follow=follow))

    async def mkdir(self, key: str, *, mode: int = 0o755, uid: int | None = None, gid: int | None = None) -> None:
        await self._storage._with(lambda root: root.mkdir(key, mode=mode, uid=uid, gid=gid))

    async def write(self, key: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        await self._storage._with(lambda root: root.write(key, data, mode=mode, uid=uid, gid=gid))

    async def read(self, key: str) -> bytes:
        return await self._storage._with(lambda root: root.read(key))

    async def put_tree(self, source: Path | None, key: str, *, uid: int, gid: int, readable: bool = False) -> None:
        await self._storage._with(lambda root: root.put_tree(source, key, uid=uid, gid=gid, readable=readable))

    async def get_tree(
        self, key: str, target: Path, *, exclude: Sequence[str] = (), scratch_dir: str = "/tmp"
    ) -> builtins.list[str]:
        return await self._storage._with(
            lambda root: root.get_tree(key, target, exclude=exclude, scratch_dir=scratch_dir)
        )

    async def remove(self, key: str) -> None:
        await self._storage._with(lambda root: root.remove(key))

    async def list(self, key: str) -> builtins.list[str]:
        return await self._storage._with(lambda root: root.list(key))
