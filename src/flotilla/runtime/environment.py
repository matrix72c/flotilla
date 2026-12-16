"""User handles; no platform connection or asynchronous primitive crosses event loops."""

from __future__ import annotations

import asyncio
import logging
import posixpath
import stat
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from flotilla import _trace
from flotilla._io import owned_io
from flotilla.core import volumes
from flotilla.models.identity import resolve_user
from flotilla.platform.base import (
    ErrorCategory,
    ExecAttempt,
    ExecOutcomeUnknown,
    ExecResult,
    ExternalPolicy,
    FlotillaError,
    ProcessSpec,
    ProcessStatus,
    refused_before_effect,
)
from flotilla.platform.fileroot import FileRoot, FileStat
from flotilla.runtime.manager import Manager, Run
from flotilla.runtime.types import CleanupReport, EnvironmentInfo, require_timeout

if TYPE_CHECKING:
    from flotilla.runtime.client import Fleet

log = logging.getLogger(__name__)


class Environment:
    def __init__(self, client: Fleet, info: EnvironmentInfo) -> None:
        self._client = client
        self._info = info
        self.id = info.environment_id
        self._cleanup_report: CleanupReport | None = None

    @property
    def agent(self) -> Service:
        if self._info.agent_service is None:
            raise RuntimeError(f"{self.id}: this environment has no agent service; name the service")
        return self.service(self._info.agent_service)

    def service(self, name: str) -> Service:
        if name not in {s.name for s in self._info.services}:
            raise KeyError(name)
        return Service(self, name)

    async def info(self) -> EnvironmentInfo:
        async def get(manager: Manager) -> EnvironmentInfo:
            return manager.info(self.id)

        return await self._client._call(get)

    async def set_egress(self, policy: ExternalPolicy) -> None:
        """Give the environment this phase's egress, keeping its peers."""
        await self._client._call(lambda manager: manager.set_egress(self.id, policy))

    async def check(self) -> None:
        await self._client._call(lambda manager: manager.check(self.id))

    async def release(self, timeout: float | None = None) -> CleanupReport:
        """Release and confirm this environment, retaining cleanup ownership on cancellation."""
        if timeout is not None:
            require_timeout(timeout)
        if self._cleanup_report is None:
            self._cleanup_report = await self._client._release_environment(self.id, timeout)
        return self._cleanup_report


class Service:
    def __init__(self, env: Environment, name: str) -> None:
        self._env = env
        self.name = name

    async def terminate(self, timeout: float | None = None) -> None:
        """Delete this service's sandbox; collect required files before calling."""
        if timeout is not None:
            require_timeout(timeout)
        # The default is read on the worker's loop: `client.config` is a deep copy of the whole spec.
        await self._env._client._call(
            lambda manager: manager.terminate(
                self._env.id, self.name, manager.cfg.runtime.close_timeout_s if timeout is None else timeout
            )
        )

    async def exec(
        self,
        argv: Sequence[str],
        *,
        timeout: float | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        uid: int | None = None,
        gid: int | None = None,
    ) -> ExecResult:
        proc_args = _args(argv, timeout if timeout is not None else 1, env)

        async def call(manager: Manager) -> ExecResult:
            attempt = ExecAttempt()

            def unsent() -> FlotillaError:
                return FlotillaError(
                    "command expired waiting for admission",
                    stage="run",
                    category=ErrorCategory.CAPACITY,
                    retryable=True,
                )

            def interrupted() -> FlotillaError:
                if attempt.sent:
                    return ExecOutcomeUnknown(
                        "environment was interrupted during the command", command_id=attempt.command_id
                    )
                return unsent()

            async def execute(run: Run) -> ExecResult:
                assert run.ready is not None
                budget = manager.cfg.runtime.exec_default_timeout_s if timeout is None else timeout
                handle = run.ready.handles[self.name]
                attributes = {"flotilla.environment_id": self._env.id, "flotilla.service": self.name}
                with _trace.span("sandbox.exec", {**attributes, "flotilla.timeout_s": budget}) as executing:
                    queued = time.monotonic()
                    # Waiting for a slot is the unsent phase of the one budget; once sent, the command gets all of it.
                    try:
                        async with asyncio.timeout(budget):
                            await manager.exec_slots.acquire()
                    except TimeoutError:
                        raise unsent() from None
                    try:
                        waited = time.monotonic() - queued
                        executing.set_attribute("flotilla.slot_wait_s", waited)
                        manager.emit("execution_admitted", self._env.id, service=self.name, elapsed_s=waited)
                        manager.get(self._env.id, self.name)
                        proc = self._spec(run, proc_args, budget, cwd, env, uid, gid)
                        try:
                            result = await manager.platform.exec(handle, proc, attempt=attempt)
                        except asyncio.CancelledError:
                            await manager.cancel_execution(self._env.id, handle, attempt)
                            raise
                        except FlotillaError as exc:
                            if not refused_before_effect(exc) and (attempt.sent or isinstance(exc, ExecOutcomeUnknown)):
                                await manager.release(self._env.id)
                            raise
                        executing.set_attribute("flotilla.exit_code", result.exit_code)
                        executing.set_attribute("flotilla.timed_out", result.timed_out)
                        return result
                    finally:
                        manager.exec_slots.release()

            return await manager.operation(self._env.id, self.name, execute, interrupted)

        # A cancelled command must finish termination confirmation before the caller can collect
        # files or issue another command in this service.
        return await self._env._client._call(call, settle_cancel=True)

    async def shell(
        self,
        command: str,
        *,
        shell: str = "/bin/sh",
        timeout: float | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        uid: int | None = None,
        gid: int | None = None,
    ) -> ExecResult:
        return await self.exec([shell, "-c", command], timeout=timeout, cwd=cwd, env=env, uid=uid, gid=gid)

    def _spec(
        self,
        run: Run,
        argv: tuple[str, ...],
        timeout: float | None,
        cwd: str | None,
        env: Mapping[str, str] | None,
        uid: int | None,
        gid: int | None,
        streams: tuple[str | None, str | None, str | None] = (None, None, None),
    ) -> ProcessSpec:
        ctx = run.plan.units[self.name].context
        return ProcessSpec(
            argv,
            ctx.uid if uid is None else uid,
            ctx.gid if gid is None else gid,
            ctx.cwd if cwd is None else cwd,
            {**ctx.env, **run.request.exec_env.get(self.name, {}), **dict(env or {})},
            timeout,
            *streams,
        )

    async def start_process(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        uid: int | None = None,
        gid: int | None = None,
        stdin: str | None = None,
        stdout: str | None = None,
        stderr: str | None = None,
    ) -> Process:
        """Start `argv` in the background. `stdin`, `stdout` and `stderr` are absolute paths in the sandbox the
        process reads its input from and writes its output to, opened as the process's identity the way a shell's
        `<`, `>` and `2>` open them."""
        args = _args(argv, 1, env)
        streams = (_path(stdin), _path(stdout), _path(stderr))

        async def call(manager: Manager) -> str:
            attempt = ExecAttempt()

            def interrupted() -> FlotillaError:
                if attempt.sent:
                    return ExecOutcomeUnknown(
                        "environment was interrupted during process start", command_id=attempt.command_id
                    )
                return FlotillaError(
                    "environment was interrupted before the process started",
                    stage="run",
                    category=ErrorCategory.CAPACITY,
                    retryable=True,
                )

            async def execute(run: Run) -> str:
                assert run.ready is not None
                handle = run.ready.handles[self.name]
                try:
                    return await manager.platform.spawn(
                        handle, self._spec(run, args, None, cwd, env, uid, gid, streams), attempt=attempt
                    )
                except asyncio.CancelledError:
                    with suppress(Exception):
                        await manager.cancel_execution(self._env.id, handle, attempt)
                    raise
                except Exception as exc:
                    if attempt.sent and not (isinstance(exc, FlotillaError) and refused_before_effect(exc)):
                        with suppress(Exception):
                            await manager.cancel_execution(self._env.id, handle, attempt)
                    raise

            return await manager.operation(self._env.id, self.name, execute, interrupted)

        async def undelivered(manager: Manager, pid: str) -> None:
            run = manager.runs.get(self._env.id)
            if run is None or run.ready is None:
                return
            # Runs inside the caller's cancellation handler: nothing may replace that CancelledError.
            with suppress(Exception):
                await manager.cancel_execution(
                    self._env.id, run.ready.handles[self.name], ExecAttempt(sent=True, command_id=pid)
                )

        pid = await self._env._client._call(call, settle_cancel=True, cancel_result=undelivered)
        return Process(self, pid)

    async def _files[T](self, operation: Callable[[FileRoot, Run, Manager], Awaitable[T]]) -> T:
        """Run `operation` on this service's `FileRoot` as one runtime operation."""

        async def call(manager: Manager) -> T:
            async def run_on(run: Run) -> T:
                assert run.ready is not None
                return await operation(manager.platform.files(run.ready.handles[self.name]), run, manager)

            return await manager.operation(self._env.id, self.name, run_on)

        return await self._env._client._call(call)

    async def stat(self, path: str, *, follow: bool = False) -> FileStat | None:
        """What is at `path` in the sandbox, or None when nothing is; `follow` looks through a link."""
        key = _key(path)
        return await self._files(lambda files, run, manager: files.stat(key, follow=follow))

    async def identity(self, user: str) -> tuple[int, int]:
        """`user` (`name`, `uid`, optionally `:group`) as `uid:gid`, by Docker's rules against the image's own
        `/etc/passwd` and `/etc/group`. Raises `ValueError` when a name is not there."""
        name, _, group = user.partition(":")
        if name.isdecimal() and group.isdecimal():
            return int(name), int(group)

        async def read(files: FileRoot, run: Run, manager: Manager) -> tuple[str | None, str | None]:
            texts: list[str | None] = []
            for key in ("etc/passwd", "etc/group"):
                found = await files.stat(key, follow=True)
                texts.append(None if found is None else (await files.read(key)).decode(errors="replace"))
            return texts[0], texts[1]

        passwd, groups = await self._files(read)
        return resolve_user(user, passwd, groups)

    async def mkdir(self, path: str, *, mode: int = 0o755, uid: int | None = None, gid: int | None = None) -> None:
        """`mkdir -p` as `uid`/`gid`, which default to the service's own identity: the directories it creates are
        theirs, with `mode`; one that exists keeps its mode and owner."""
        if not 0 <= mode <= 0o777:
            raise ValueError("invalid directory mode")
        key = _key(path)

        async def make(files: FileRoot, run: Run, manager: Manager) -> None:
            ctx = run.plan.units[self.name].context
            await files.mkdir(key, mode=mode, uid=ctx.uid if uid is None else uid, gid=ctx.gid if gid is None else gid)

        await self._files(make)

    async def read_file(self, path: str) -> bytes:
        key = _key(path)
        return await self._files(lambda files, run, manager: files.read(key))

    async def write_file(
        self, path: str, data: bytes, *, mode: int = 0o644, uid: int | None = None, gid: int | None = None
    ) -> None:
        """Write one file as `uid`/`gid`, defaulting to the service's identity."""
        if not 0 <= mode <= 0o777:
            raise ValueError("invalid file mode")
        key = _key(path)

        async def write(files: FileRoot, run: Run, manager: Manager) -> None:
            ctx = run.plan.units[self.name].context
            await files.write(
                key, data, mode=mode, uid=ctx.uid if uid is None else uid, gid=ctx.gid if gid is None else gid
            )

        await self._files(write)

    async def upload_file(self, source: str | Path, target: str) -> None:
        path = Path(source)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("upload requires a regular file")
        data = await owned_io(path.read_bytes)
        await self.write_file(target, data, mode=stat.S_IMODE(info.st_mode) & 0o777)

    async def download_file(self, source: str, target: str | Path) -> None:
        data = await self.read_file(source)
        path = Path(target)
        if path.is_symlink():
            raise ValueError("download destination is a symlink")
        await owned_io(path.write_bytes, data)

    async def upload_dir(
        self, source: str | Path, target: str, *, uid: int | None = None, gid: int | None = None
    ) -> None:
        """Copy a directory into the sandbox, owned by `uid`/`gid`, which default to the service's own identity.

        Files placed for another identity to use, such as a non-root Actor's Skills, are placed as root
        (`uid=0`), as with `docker cp`, and made readable by every identity: they keep the package's modes, and
        one checked out under a restrictive umask would hide its files from the identity they are for.
        """
        local, key = Path(source), _key(target)

        async def put(files: FileRoot, run: Run, manager: Manager) -> None:
            ctx = run.plan.units[self.name].context
            owner = (ctx.uid if uid is None else uid, ctx.gid if gid is None else gid)
            await files.put_tree(local, key, uid=owner[0], gid=owner[1], readable=uid == 0)

        await self._files(put)

    async def download_dir(self, source: str, target: str | Path, *, exclude: Sequence[str] = ()) -> None:
        """Fetch a directory by Harbor's rules: links inside it are kept, the rest are skipped and logged."""
        key = _key(source)

        async def get(files: FileRoot, run: Run, manager: Manager) -> list[str]:
            scratch = volumes.scratch_dir(run.plan.units[self.name], manager.cfg.transfer.scratch_dir)
            return await files.get_tree(key, Path(target), exclude=exclude, scratch_dir=scratch)

        skipped = await self._files(get)
        if skipped:
            log.warning(
                "%s: skipped %d links or special files under %s: %s",
                self.name,
                len(skipped),
                source,
                ", ".join(skipped[:20]),
            )


class Process:
    def __init__(self, service: Service, pid: str) -> None:
        self.service = service
        self.id = pid

    async def status(self) -> ProcessStatus:
        service = self.service

        async def call(manager: Manager) -> ProcessStatus:
            async def get(run: Run) -> ProcessStatus:
                assert run.ready is not None
                result = await manager.platform.status(run.ready.handles[service.name], self.id)
                if not result.found and run.monitor:
                    raise run.monitor.mark_lost("background process record disappeared")
                return result

            return await manager.operation(service._env.id, service.name, get)

        return await service._env._client._call(call)

    async def wait(self, *, timeout: float | None = None, poll_interval: float = 0.2) -> ProcessStatus:
        """Wait for exit. A waiter timeout does not terminate the remote process."""
        if timeout is not None:
            require_timeout(timeout)
        require_timeout(poll_interval, "poll_interval")
        async with asyncio.timeout(timeout):
            while True:
                result = await self.status()
                if not result.running:
                    return result
                await asyncio.sleep(poll_interval)

    async def stop(self) -> None:
        """Confirm process stop, or reclaim its environment before returning.

        An already-exited process is confirmed without side effects. A vanished
        record or an unconfirmable stop invalidates the environment: it is
        released and `ExecOutcomeUnknown` is raised, like foreground
        cancellation. Callers must not score the attempt or keep using the
        environment afterwards. This operation never replays the original
        command.
        """
        service = self.service

        async def call(manager: Manager) -> None:
            run = manager.get(service._env.id, service.name)
            assert run.ready is not None
            await manager.cancel_execution(
                service._env.id, run.ready.handles[service.name], ExecAttempt(sent=True, command_id=self.id)
            )
            if run.released:
                raise ExecOutcomeUnknown(
                    "process stop could not be confirmed; environment reclaimed",
                    command_id=self.id,
                ) from None

        await service._env._client._call(call, settle_cancel=True)


def _args(argv: Sequence[str], timeout: float, env: Mapping[str, str] | None) -> tuple[str, ...]:
    if isinstance(argv, str) or not argv or any(not isinstance(a, str) or "\0" in a for a in argv):
        raise ValueError("argv must be a nonempty sequence of strings without NUL")
    require_timeout(timeout)
    if env and any(not k or "=" in k or "\0" in k or "\0" in v for k, v in env.items()):
        raise ValueError("invalid execution environment")
    return tuple(argv)


def _path(path: str | None) -> str | None:
    """A sandbox path a process stream is redirected to, normalized; None stays None."""
    return None if path is None else "/" + _key(path)


def _key(path: str) -> str:
    """A sandbox path as a key of the instance's `FileRoot` (rooted at `/`)."""
    if not path.startswith("/"):
        raise ValueError(f"sandbox paths are absolute: {path!r}")
    return posixpath.normpath(path).lstrip("/")
