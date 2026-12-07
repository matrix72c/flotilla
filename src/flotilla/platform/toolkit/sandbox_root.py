"""A file root inside a sandbox, operated through the `Platform` file interface and command channel."""

from __future__ import annotations

import asyncio
import builtins
import functools
import importlib.resources
import logging
import posixpath
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from flotilla._io import owned_io
from flotilla.platform.base import (
    Clock,
    ErrorCategory,
    ExecOutcomeUnknown,
    ExecResult,
    FlotillaError,
    InstanceHandle,
    Platform,
    ProcessSpec,
)
from flotilla.platform.clock import SystemClock
from flotilla.platform.fileroot import (
    FileKind,
    FileStat,
    TreeEntry,
    key_parts,
    readable_mode,
    scan_tree,
    unpack_dir,
)

log = logging.getLogger(__name__)

BUSYBOX_DIR = "/.flotilla/bin"
BUSYBOX = f"{BUSYBOX_DIR}/busybox"

#: The largest file, or fetched archive, one transfer through the file interface carries.
TRANSFER_LIMIT_BYTES = 512 * 1024 * 1024

# `stat -c %F` names, as BusyBox prints them.
_KINDS: dict[str, FileKind] = {
    "regular file": "file",
    "regular empty file": "file",
    "directory": "dir",
    "symbolic link": "link",
}

#: How a file root runs its root commands: the platform's `exec`, or one the backend gives for its own maintenance.
RootCommand = Callable[[InstanceHandle, ProcessSpec], Awaitable[ExecResult]]

# Files `put_tree` writes at once: enough to hide the latency of single requests, few enough to bound the file
# data in flight (each file is read whole).
PARALLEL_WRITES = 8

# Environment for root commands: just enough to find the image's tools (process env is exactly ProcessSpec.env).
_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}

# execd keeps its command-output directory at /tmp/opensandbox-execd (mode 0700) inside every unit. A volume that
# some unit mounts at /tmp shows that directory at its top level from every other mount of the same volume, and
# once it is group- or other-writable execd answers HTTP 500 RUNTIME_ERROR "command output directory
# /tmp/opensandbox-execd has unsafe permissions" to every command: nothing can then be run to undo it.
EXECD_OUTPUT_DIR = "opensandbox-execd"


async def _together(work: Iterable[Coroutine[Any, Any, None]]) -> None:
    """Run all; on any failure cancel the rest, wait for them, and raise the failure itself, not a group."""
    try:
        async with asyncio.TaskGroup() as group:
            for aw in work:
                group.create_task(aw)
    except* Exception as failures:
        raise failures.exceptions[0] from None


@functools.cache
def busybox_binary() -> bytes:
    """The pinned static BusyBox, shipped as package data at `flotilla/share/bin/busybox`."""
    return importlib.resources.files("flotilla.share").joinpath("bin", "busybox").read_bytes()


class SandboxRoot:
    """The file root at `prefix` inside a sandbox: `/` for a unit's own filesystem, a mount point for storage
    mounted into it.

    Every request goes straight to the platform. Ownership and permission changes and existence checks run as
    root commands with `timeout_s` each; `tool_env` is added to the environment of `execute`; `label` names the
    sandbox in error messages. `busybox=True` runs those commands through the instance's BusyBox, the one tool a
    unit is sure to have; otherwise they are the image's own tools. `run` runs those commands instead of the
    platform's `exec`: a backend whose plain `exec` keeps the instance's dropped capabilities passes one that does
    not, so a file operation works whatever the instance dropped.

    Failures raise `FlotillaError` without a stage, the platform's own errors as it raised them (see
    `FileRoot`).
    """

    def __init__(
        self,
        platform: Platform,
        handle: InstanceHandle,
        prefix: str,
        *,
        clock: Clock | None = None,
        timeout_s: float = 300.0,
        tool_env: Mapping[str, str] | None = None,
        label: str = "sandbox",
        busybox: bool = False,
        limit: int | None = TRANSFER_LIMIT_BYTES,
        run: RootCommand | None = None,
    ) -> None:
        if not posixpath.isabs(prefix):
            raise ValueError(f"prefix must be absolute: {prefix!r}")
        self.handle = handle
        self.prefix = prefix
        self._platform = platform
        self._clock = clock if clock is not None else SystemClock()
        self._timeout_s = timeout_s
        self._tool_env = dict(tool_env or {})
        self._label = label
        self._busybox = busybox
        self._limit = limit
        self._run_root = run

    def path(self, key: str) -> str:
        """Absolute path of `key` inside the sandbox."""
        return posixpath.join(self.prefix, *key_parts(key))

    async def mkdir(self, key: str, *, mode: int = 0o755, uid: int | None = None, gid: int | None = None) -> None:
        await self._make_dir(self.path(key), mode, uid or 0, gid or 0)

    async def remove(self, key: str) -> None:
        if not key:
            raise ValueError("refusing to remove the shared root itself")
        await self._run(("rm", "-rf", "--", self.path(key)))

    async def chown(self, key: str, uid: int, gid: int) -> None:
        """Change the owner of `key` itself to `uid:gid`, not recursively."""
        await self._run(("chown", f"{uid}:{gid}", "--", self.path(key)))

    async def execute(self, argv: tuple[str, ...], *, timeout_s: float) -> ExecResult:
        """Run a configured management tool with an explicit, bounded lifetime."""
        return await self._run(argv, timeout_s=timeout_s, env={**_ENV, **self._tool_env})

    async def write(self, key: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        """Write as root, then set the target owner and mode. The parent must exist.

        chown may clear setuid/setgid, so chmod comes last.
        """
        await self._platform.write_file(self.handle, self.path(key), data, mode=mode, uid=0, gid=0)
        if (uid, gid) != (0, 0):
            await self.chown(key, uid, gid)
            await self.chmod(key, mode)

    async def read(self, key: str) -> bytes:
        data = await self._platform.read_file(self.handle, self.path(key))
        if self._limit is not None and len(data) > self._limit:
            raise ValueError("file exceeds transfer limit")
        return data

    async def open_permissions(self, key: str) -> None:
        """Make `key` and its contents readable and writable by every identity, except execd's own directory.

        Root of a privileged-runtime instance (sysbox user namespace) is not the storage owner of root-created
        content, so default 755/644 content is read-only to it; the platform has no inheritable default ACL.
        The top level is opened without recursion and every entry below it recursively, so `EXECD_OUTPUT_DIR`
        keeps its mode.
        """
        path = self.path(key)
        await self._run(("chmod", "a+rwX", "--", path))
        for entry in await self.list(key):
            if entry != EXECD_OUTPUT_DIR:
                await self._run(("chmod", "-R", "a+rwX", "--", f"{path}/{entry}"))

    async def chmod(self, key: str, mode: int) -> None:
        """Set the permission bits of `key` (restores mode after a non-root write)."""
        await self._run(("chmod", f"{mode:04o}", "--", self.path(key)))

    async def stat(self, key: str, *, follow: bool = False) -> FileStat | None:
        """Read the kind and numeric metadata without losing special permission bits; None when `key` is missing.

        Only "command ran but reported No such file" counts as missing; any other non-zero exit raises as a fault
        instead of being taken as an answer.

        Retries the transport when the outcome is unknown or transiently failed: `stat` is side-effect-free, so
        an unknown response can safely be repeated for this read (Runtime_API.md documents the cap: five
        attempts, 0.5/1/2/4 second delays, 30-second retry-admission window). Command exit failures and
        malformed output are not retried. Cancellation interrupts the recovery wait.
        """
        path = self.path(key)
        deadline = self._clock.monotonic() + 30.0
        delays = (0.5, 1.0, 2.0, 4.0)
        result: ExecResult | None = None
        for attempt in range(5):
            try:
                flags = ("-L",) if follow else ()
                result = await self._run((BUSYBOX, "stat", *flags, "-c", "%a %u %g %s %F", "--", path), check=False)
            except FlotillaError as exc:
                unknown = isinstance(exc, ExecOutcomeUnknown)
                recoverable = unknown or (
                    exc.retryable and exc.category in (ErrorCategory.TRANSIENT, ErrorCategory.RATE_LIMITED)
                )
                if not recoverable:
                    raise
                # This bounds retry admission, not the duration of an in-flight remote call.
                if attempt < len(delays) and self._clock.monotonic() + delays[attempt] < deadline:
                    await self._clock.sleep(delays[attempt])
                    if self._clock.monotonic() < deadline:
                        continue
                exc.add_note(
                    f"stat transport recovery exhausted after {attempt + 1} attempts (5 attempts / 30s admission limit)"
                )
                raise
            else:
                if attempt:
                    log.warning("%s stat transport recovered after %d attempts", self._label.capitalize(), attempt + 1)
                break
        assert result is not None
        if result.timed_out:
            raise FlotillaError(f"{self._label} stat timed out", category=ErrorCategory.TRANSIENT, retryable=True)
        if result.exit_code != 0:
            stderr = result.stderr.decode(errors="replace").strip()[-300:]
            if "No such file" in stderr:
                return None
            raise FlotillaError(
                f"{self._label} stat {path} exited {result.exit_code}: {stderr}",
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            )
        try:
            mode, uid, gid, size, kind = result.stdout.decode("ascii").strip().split(maxsplit=4)
            values = FileStat(int(mode, 8), int(uid), int(gid), int(size), _KINDS.get(kind, "other"))
            if not 0 <= values.mode <= 0o7777 or min(values.uid, values.gid, values.size) < 0:
                raise ValueError("invalid numeric metadata")
            return values
        except (UnicodeError, ValueError) as exc:
            raise FlotillaError(
                f"{self._label} returned invalid stat metadata",
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            ) from exc

    async def list(self, key: str) -> list[str]:
        result = await self._run(("ls", "-1A", "--", self.path(key)))
        return result.stdout.decode().splitlines()

    async def put_tree(self, source: Path | None, key: str, *, uid: int, gid: int, readable: bool = False) -> None:
        """Copy one file or directory into the sandbox through the file interface, written as `uid:gid`.

        `source=None` only creates the empty directory `key`. A directory source is copied into `key`, a file
        source lands at `key` itself. Every directory is created, with its permission bits (`a+rX` added when
        `readable`), before anything is put below it; files keep their bits and are written `PARALLEL_WRITES` at a
        time.
        """
        target = self.path(key)
        if source is None:
            await self._make_dir(target, 0o755, uid, gid)
            return
        entries = await owned_io(scan_tree, source, self._limit)
        if readable:
            entries = tuple(TreeEntry(e.parts, readable_mode(e.mode, e.is_dir), e.is_dir) for e in entries)
        if not entries[0].is_dir:
            await self._make_dir(posixpath.dirname(target), 0o755, uid, gid)
            await self._write_file(target, await owned_io(source.read_bytes), entries[0].mode, uid, gid)
            return

        def at(entry: TreeEntry) -> str:
            return posixpath.join(target, *entry.parts)

        dirs = [entry for entry in entries if entry.is_dir]
        for depth in range(max(len(e.parts) for e in dirs) + 1):
            level = [entry for entry in dirs if len(entry.parts) == depth]
            await _together(self._make_dir(at(e), e.mode, uid, gid) for e in level)
        files = iter(entry for entry in entries if not entry.is_dir)

        async def writer() -> None:
            for entry in files:
                data = await owned_io(source.joinpath(*entry.parts).read_bytes)
                await self._write_file(at(entry), data, entry.mode, uid, gid)

        await _together(writer() for _ in range(min(PARALLEL_WRITES, len(entries) - len(dirs))))

    async def _make_dir(self, path: str, mode: int, uid: int, gid: int) -> None:
        await self._platform.make_dir(self.handle, path, mode=mode, uid=uid, gid=gid)

    async def _write_file(self, path: str, data: bytes, mode: int, uid: int, gid: int) -> None:
        await self._platform.write_file(self.handle, path, data, mode=mode, uid=uid, gid=gid)

    async def get_tree(
        self, key: str, target: Path, *, exclude: Sequence[str] = (), scratch_dir: str = "/tmp"
    ) -> builtins.list[str]:
        """Pack directory `key` in the sandbox, read the archive back and unpack it into local `target`."""
        scratch = f"{scratch_dir}/flotilla-{uuid.uuid4().hex}.tar"
        flags = tuple(f"--exclude={pattern}" for pattern in exclude)
        try:
            packed = await self._run((BUSYBOX, "tar", *flags, "-cf", scratch, "-C", self.path(key), "."), check=False)
            self._success(packed)
            data = await self._platform.read_file(self.handle, scratch)
            if self._limit is not None and len(data) > self._limit:
                raise ValueError("archive exceeds transfer limit")
            return await owned_io(unpack_dir, data, target, self._limit)
        finally:
            with suppress(Exception):
                await self._run((BUSYBOX, "rm", "-f", scratch), check=False)

    @staticmethod
    def _success(result: ExecResult) -> None:
        if result.exit_code != 0 or result.timed_out:
            raise FlotillaError(
                f"file transfer command failed: {result.stderr[-1024:]!r}",
                category=ErrorCategory.INVALID,
                retryable=False,
            )

    async def _run(
        self,
        argv: tuple[str, ...],
        *,
        timeout_s: float | None = None,
        env: dict[str, str] | None = None,
        check: bool = True,
    ) -> ExecResult:
        """Run one root command once. `check=False` returns a non-zero exit to the caller, which interprets the
        exit code itself (`stat`). The platform's errors are raised as it raised them; only `stat`
        retries them."""
        if self._busybox and argv[0] != BUSYBOX:
            argv = (BUSYBOX, *argv)
        proc = ProcessSpec(
            argv=argv,
            uid=0,
            gid=0,
            cwd="/",
            env=_ENV if env is None else env,
            timeout_s=self._timeout_s if timeout_s is None else timeout_s,
        )

        run = self._platform.exec if self._run_root is None else self._run_root
        result = await run(self.handle, proc)
        if check and result.exit_code != 0:
            stderr = result.stderr.decode(errors="replace").strip()[-500:]
            raise FlotillaError(
                f"{self._label} command {' '.join(argv)} exited {result.exit_code}: {stderr}",
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            )
        return result


class InstanceRoot(SandboxRoot):
    """An instance's own filesystem, rooted at `/`: the `FileRoot` an "exec + files" backend gives for a handle.

    Files and directories are written through the file interface as the owner they are for, which on a platform
    that routes a request by identity (OpenSandbox execd) is the identity that writes them
    (`Capabilities.file_owner_needs`). Everything else runs through the instance's BusyBox as root.
    """

    def __init__(
        self,
        platform: Platform,
        handle: InstanceHandle,
        *,
        clock: Clock | None = None,
        timeout_s: float = 300.0,
        limit: int | None = TRANSFER_LIMIT_BYTES,
        run: RootCommand | None = None,
    ) -> None:
        super().__init__(
            platform,
            handle,
            "/",
            clock=clock,
            timeout_s=timeout_s,
            label="instance",
            busybox=True,
            limit=limit,
            run=run,
        )

    async def write(self, key: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        if self._limit is not None and len(data) > self._limit:
            raise ValueError("file exceeds transfer limit")
        await self._write_file(self.path(key), data, mode, uid, gid)
