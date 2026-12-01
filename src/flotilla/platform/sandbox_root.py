"""A file root inside a sandbox, operated through the `Platform` file interface and command channel."""

from __future__ import annotations

import logging
import posixpath
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Protocol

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
    Stage,
    at_stage,
)
from flotilla.platform.clock import SystemClock
from flotilla.platform.fileroot import FileStat, key_parts, pack_dir, pack_file, unpack_dir

log = logging.getLogger(__name__)

BUSYBOX = "/.flotilla/bin/busybox"

# Environment for root commands: just enough to find the image's tools (process env is exactly ProcessSpec.env).
_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}


class Lease(Protocol):
    """Admission for requests to a sandbox whose use can pause or be lost, and whose requests can go unanswered."""

    def ensure_alive(self, stage: Stage) -> None:
        """Raise if the sandbox can no longer be used. Does not wait."""
        ...

    async def admit(self, stage: Stage) -> None:
        """Wait while use is paused; raise once the sandbox can no longer be used."""
        ...

    async def send[T](self, request: Callable[[], Awaitable[T]]) -> T:
        """Send one request, bounded with the other requests in flight; record it when its answer is lost."""
        ...

    async def until_lost[T](self, aw: Awaitable[T], stage: Stage) -> T:
        """Complete `aw`, or cancel it and raise on `stage` once the sandbox can no longer be used."""
        ...


class SandboxRoot:
    """The file root at `prefix` inside a sandbox: `/` for a unit's own filesystem, a mount point for storage
    mounted into it.

    Without a `lease` every request goes straight to the platform. With one, writes wait for admission, reads
    refuse rather than wait, and each request goes through the lease. Ownership and permission changes, renames
    and existence checks run as root commands with `timeout_s` each; `tool_env` is added to the environment of
    `execute`; `label` names the sandbox in error messages. `handle` is the instance requests go to; whoever owns
    the lease may point it at a new instance.
    """

    def __init__(
        self,
        platform: Platform,
        handle: InstanceHandle,
        prefix: str,
        *,
        clock: Clock | None = None,
        lease: Lease | None = None,
        timeout_s: float = 300.0,
        tool_env: Mapping[str, str] | None = None,
        other_mounts: tuple[str, ...] = (),
        label: str = "sandbox",
    ) -> None:
        if not posixpath.isabs(prefix):
            raise ValueError(f"prefix must be absolute: {prefix!r}")
        self.handle = handle
        self.prefix = prefix
        self._platform = platform
        self._clock = clock if clock is not None else SystemClock()
        self._lease = lease
        self._timeout_s = timeout_s
        self._tool_env = dict(tool_env or {})
        self._mounts = (prefix, *other_mounts)
        self._label = label

    def path(self, key: str) -> str:
        """Absolute path of `key` inside the sandbox."""
        return posixpath.join(self.prefix, *key_parts(key))

    async def mkdir(self, key: str, *, stage: Stage) -> None:
        await self._run(("mkdir", "-p", "--", self.path(key)), stage)

    async def remove(self, key: str, *, stage: Stage) -> None:
        if not key:
            raise ValueError("refusing to remove the shared root itself")
        await self._run(("rm", "-rf", "--", self.path(key)), stage)

    async def chown(self, key: str, uid: int, gid: int, *, stage: Stage) -> None:
        """Change the directory's own owner to `uid:gid` (non-recursive; volumes without initial content use the
        manifest owner)."""
        await self._run(("chown", f"{uid}:{gid}", "--", self.path(key)), stage)

    async def execute(self, argv: tuple[str, ...], *, timeout_s: float, stage: Stage) -> ExecResult:
        """Run a configured management tool with an explicit, bounded lifetime."""
        return await self._run(argv, stage, timeout_s=timeout_s, env={**_ENV, **self._tool_env})

    async def write(self, key: str, data: bytes, *, mode: int, uid: int, gid: int, stage: Stage) -> None:
        """Write as root, then restore the target owner and mode. The parent must exist.

        The platform uid/gid is the actual writer identity; the local owner cannot write into root-created staging.
        chown may clear setuid/setgid, so chmod comes last.
        """
        await self._admit(stage)
        path = self.path(key)
        try:
            await self._send(lambda: self._platform.write_file(self.handle, path, data, mode=mode, uid=0, gid=0))
        except FlotillaError as exc:
            raise at_stage(exc, stage) from exc
        if (uid, gid) != (0, 0):
            await self.chown(key, uid, gid, stage=stage)
            await self.chmod(key, mode, stage=stage)

    async def read(self, key: str, *, stage: Stage) -> bytes:
        self._ensure_alive(stage)
        path = self.path(key)
        try:
            return await self._send(lambda: self._platform.read_file(self.handle, path))
        except FlotillaError as exc:
            raise at_stage(exc, stage) from exc

    async def read_image_file(self, path: str, *, stage: Stage) -> bytes:
        """Read a file shipped in the sandbox's image itself, never a path on a storage mount."""
        normalized = posixpath.normpath(path)
        if (
            normalized != path
            or not posixpath.isabs(path)
            or any(path == mount or path.startswith(mount.rstrip("/") + "/") for mount in self._mounts)
        ):
            raise ValueError(f"not an Anchor image path: {path!r}")
        self._ensure_alive(stage)
        try:
            return await self._send(lambda: self._platform.read_file(self.handle, path))
        except FlotillaError as exc:
            raise at_stage(exc, stage) from exc

    async def rename(self, src_key: str, dest_key: str, *, stage: Stage) -> None:
        """Atomic rename (staging -> final directory). Fails without overwriting if the target exists.

        `mv -n` **silently succeeds** when the target exists (exit 0, nothing moved; verified on BusyBox 1.36), so the
        exit code is not enough: check that the source is gone afterwards. Otherwise a concurrent second publisher
        would think the rename succeeded and write its own digest to the manifest while the final directory holds
        someone else's content.
        """
        if not src_key or not dest_key:
            raise ValueError("neither end of rename may be the shared root itself")
        # `mv -T` treats the target as a file, not "move into directory"; `-n` does not overwrite an existing target.
        await self._run(("mv", "-Tn", "--", self.path(src_key), self.path(dest_key)), stage)
        if await self.exists(src_key, stage=stage):
            raise FlotillaError(
                f"rename had no effect: {src_key} still exists (target {dest_key} already exists)",
                stage=stage,
                category=ErrorCategory.INVALID,
                retryable=False,
            )

    async def exists(self, key: str, *, stage: Stage) -> bool:
        """Whether `key` exists.

        Uses `ls -d` (an applet in the management image) rather than `test`: the latter is not in the image, and 127
        would be misread as "missing". Only "command ran but reported No such file" counts as missing; any other
        non-zero exit raises as a fault instead of being taken as an answer.
        """
        path = self.path(key)
        result = await self._run(("ls", "-d", "--", path), stage, read_only=True, check=False)
        if result.exit_code == 0:
            return True
        stderr = result.stderr.decode(errors="replace")
        if "No such file" in stderr or ("not found" in stderr and path in stderr):
            return False
        raise FlotillaError(
            f"{self._label} ls -d {path} exited {result.exit_code}: {stderr.strip()[-300:]}",
            stage=stage,
            category=ErrorCategory.TRANSIENT,
            retryable=True,
        )

    async def open_permissions(self, key: str, *, stage: Stage) -> None:
        """Make `key` and its contents readable and writable by every identity (`chmod -R a+rwX`).

        Root of a privileged-runtime instance (sysbox user namespace) is not the storage owner of root-created
        content, so default 755/644 content is read-only to it; the platform has no inheritable default ACL.
        """
        await self._run(("chmod", "-R", "a+rwX", "--", self.path(key)), stage)

    async def chmod(self, key: str, mode: int, *, stage: Stage) -> None:
        """Set the permission bits of `key` (restores mode after publishing)."""
        await self._run(("chmod", f"{mode:04o}", "--", self.path(key)), stage)

    async def stat(self, key: str, *, stage: Stage) -> FileStat:
        """Read numeric metadata without losing special permission bits.

        Retries the transport when the outcome is unknown or transiently failed: `stat` is side-effect-free, so
        an unknown response can safely be repeated for this read (Runtime_API.md documents the cap: five
        attempts, 0.5/1/2/4 second delays, 30-second retry-admission window). Command exit failures and
        malformed output are not retried. Cancellation or loss of the lease interrupts the recovery wait.
        """
        path = self.path(key)
        deadline = self._clock.monotonic() + 30.0
        delays = (0.5, 1.0, 2.0, 4.0)
        result: ExecResult | None = None
        for attempt in range(5):
            try:
                result = await self._run(
                    (BUSYBOX, "stat", "-c", "%a %u %g %s", "--", path), stage, read_only=True, check=False
                )
            except FlotillaError as exc:
                # `_run` restages the error (a copy when the stage differs) with the original as `__cause__`; an
                # unknown command outcome is recognizable in either form.
                unknown = isinstance(exc, ExecOutcomeUnknown) or isinstance(exc.__cause__, ExecOutcomeUnknown)
                recoverable = unknown or (
                    exc.retryable and exc.category in (ErrorCategory.TRANSIENT, ErrorCategory.RATE_LIMITED)
                )
                if not recoverable:
                    raise
                # This bounds retry admission, not the duration of an in-flight remote call.
                if attempt < len(delays) and self._clock.monotonic() + delays[attempt] < deadline:
                    await self._until_lost(self._clock.sleep(delays[attempt]), stage)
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
            raise FlotillaError(
                f"{self._label} stat timed out", stage=stage, category=ErrorCategory.TRANSIENT, retryable=True
            )
        if result.exit_code != 0:
            stderr = result.stderr.decode(errors="replace").strip()[-300:]
            raise FlotillaError(
                f"{self._label} stat {path} exited {result.exit_code}: {stderr}",
                stage=stage,
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            )
        try:
            mode, uid, gid, size = result.stdout.decode("ascii").split()
            values = FileStat(int(mode, 8), int(uid), int(gid), int(size))
            if not 0 <= values.mode <= 0o7777 or min(values.uid, values.gid, values.size) < 0:
                raise ValueError("invalid numeric metadata")
            return values
        except (UnicodeError, ValueError) as exc:
            raise FlotillaError(
                f"{self._label} returned invalid stat metadata",
                stage=stage,
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            ) from exc

    async def list(self, key: str, *, stage: Stage) -> list[str]:
        result = await self._run(("ls", "-1A", "--", self.path(key)), stage)
        return result.stdout.decode().splitlines()

    async def put_tree(
        self, source: Path | None, key: str, *, uid: int, gid: int, stage: Stage, scratch_dir: str = "/tmp"
    ) -> None:
        """Copy one file or directory into the sandbox, as the identity that will use it.

        `source=None` only creates an empty directory. A directory source is extracted into `key`; a file source
        lands at `key` itself. The archive is staged in `scratch_dir`, where `uid:gid` can read it, and removed
        afterwards; removal must not mask the transfer error.
        """
        target = self.path(key)
        scratch = f"{scratch_dir}/flotilla-{uuid.uuid4().hex}.tar"
        # A file lands at `target` itself, so its archive extracts under the target's parent.
        is_file = source is not None and source.is_file()
        root = posixpath.dirname(target) if is_file else target

        def spec(argv: tuple[str, ...]) -> ProcessSpec:
            return ProcessSpec(argv=argv, uid=uid, gid=gid, cwd="/", env=_ENV, timeout_s=120.0)

        await self._admit(stage)
        try:
            if source is not None:
                data = (
                    await owned_io(pack_file, source, posixpath.basename(target))
                    if is_file
                    else await owned_io(pack_dir, source)
                )
                await self._send(
                    lambda: self._platform.write_file(self.handle, scratch, data, mode=0o600, uid=uid, gid=gid)
                )
            self._success(await self._exec_as(spec((BUSYBOX, "mkdir", "-p", root))), stage)
            if source is not None:
                self._success(await self._exec_as(spec((BUSYBOX, "tar", "-xf", scratch, "-C", root))), stage)
        finally:
            with suppress(Exception):
                await self._exec_as(spec((BUSYBOX, "rm", "-f", scratch)))

    async def get_tree(self, key: str, target: Path, *, stage: Stage, scratch_dir: str = "/tmp") -> None:
        """Pack directory `key` in the sandbox, read the archive back and unpack it into local `target`."""
        scratch = f"{scratch_dir}/flotilla-{uuid.uuid4().hex}.tar"
        try:
            packed = await self._run((BUSYBOX, "tar", "-cf", scratch, "-C", self.path(key), "."), stage, check=False)
            self._success(packed, stage)
            self._ensure_alive(stage)
            try:
                data = await self._send(lambda: self._platform.read_file(self.handle, scratch))
            except FlotillaError as exc:
                raise at_stage(exc, stage) from exc
            await owned_io(unpack_dir, data, target)
        finally:
            with suppress(Exception):
                await self._run((BUSYBOX, "rm", "-f", scratch), stage, check=False)

    async def _exec_as(self, proc: ProcessSpec) -> ExecResult:
        return await self._send(lambda: self._platform.exec(self.handle, proc))

    @staticmethod
    def _success(result: ExecResult, stage: Stage) -> None:
        if result.exit_code != 0 or result.timed_out:
            raise FlotillaError(
                f"file transfer command failed: {result.stderr[-1024:]!r}",
                stage=stage,
                category=ErrorCategory.INVALID,
                retryable=False,
            )

    def _ensure_alive(self, stage: Stage) -> None:
        if self._lease is not None:
            self._lease.ensure_alive(stage)

    async def _admit(self, stage: Stage) -> None:
        if self._lease is not None:
            await self._lease.admit(stage)

    async def _send[T](self, request: Callable[[], Awaitable[T]]) -> T:
        if self._lease is None:
            return await request()
        return await self._lease.send(request)

    async def _until_lost[T](self, aw: Awaitable[T], stage: Stage) -> T:
        if self._lease is None:
            return await aw
        return await self._lease.until_lost(aw, stage)

    async def _run(
        self,
        argv: tuple[str, ...],
        stage: Stage,
        *,
        timeout_s: float | None = None,
        env: dict[str, str] | None = None,
        read_only: bool = False,
        check: bool = True,
    ) -> ExecResult:
        """Run one root command once. `read_only` refuses (instead of waiting) while the lease is paused;
        `check=False` returns a non-zero exit to the caller, which interprets the exit code itself (`stat`,
        `exists`). Transport errors are staged and raised; only `stat` retries them."""
        if read_only:
            self._ensure_alive(stage)
        else:
            await self._admit(stage)
        proc = ProcessSpec(
            argv=argv,
            uid=0,
            gid=0,
            cwd="/",
            env=_ENV if env is None else env,
            timeout_s=self._timeout_s if timeout_s is None else timeout_s,
        )

        async def send() -> ExecResult:
            try:
                return await self._send(lambda: self._platform.exec(self.handle, proc))
            except FlotillaError as exc:
                raise at_stage(exc, stage) from exc

        result = await self._until_lost(send(), stage)
        if check and result.exit_code != 0:
            stderr = result.stderr.decode(errors="replace").strip()[-500:]
            raise FlotillaError(
                f"{self._label} command {' '.join(argv)} exited {result.exit_code}: {stderr}",
                stage=stage,
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            )
        return result
