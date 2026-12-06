"""User handles; no platform connection or asynchronous primitive crosses event loops."""

from __future__ import annotations

import asyncio
import logging
import stat
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from flotilla._io import owned_io
from flotilla.core import volumes
from flotilla.platform.base import (
    ErrorCategory,
    ExecAttempt,
    ExecOutcomeUnknown,
    ExecResult,
    FlotillaError,
    ProcessSpec,
    ProcessStatus,
    refused_before_effect,
)
from flotilla.platform.fileroot import MAX_TRANSFER_BYTES, pack_dir, unpack_dir
from flotilla.runtime.manager import Manager, Run
from flotilla.runtime.types import CleanupReport, EnvironmentInfo, require_timeout

if TYPE_CHECKING:
    from flotilla.runtime.client import Flotilla

log = logging.getLogger(__name__)


class Environment:
    def __init__(self, client: Flotilla, info: EnvironmentInfo) -> None:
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

    async def set_internet(self, enabled: bool) -> None:
        """Restore the original external policy or isolate the environment, keeping its peers."""
        await self._client._call(lambda manager: manager.set_internet(self.id, enabled))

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
                self._env.id, self.name, manager.cfg.timeouts.close if timeout is None else timeout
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
                if budget > manager.cfg.limits.exec_timeout:
                    raise ValueError("command timeout exceeds limits.exec_timeout")
                handle = run.ready.handles[self.name]
                queued = time.monotonic()
                # Waiting for a slot is the unsent phase of the one budget; once sent, the command gets all of it.
                try:
                    async with asyncio.timeout(budget):
                        await manager.exec_slots.acquire()
                except TimeoutError:
                    raise unsent() from None
                try:
                    manager.emit(
                        "execution_admitted", self._env.id, service=self.name, elapsed_s=time.monotonic() - queued
                    )
                    manager.get(self._env.id, self.name)
                    proc = self._spec(run, proc_args, budget, cwd, env, uid, gid)
                    try:
                        return await manager.platform.exec(handle, proc, attempt=attempt)
                    except asyncio.CancelledError:
                        await manager.cancel_execution(self._env.id, handle, attempt)
                        raise
                    except FlotillaError as exc:
                        if not refused_before_effect(exc) and (attempt.sent or isinstance(exc, ExecOutcomeUnknown)):
                            await manager.release(self._env.id)
                        raise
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
    ) -> ProcessSpec:
        ctx = run.plan.units[self.name].context
        return ProcessSpec(
            argv,
            ctx.uid if uid is None else uid,
            ctx.gid if gid is None else gid,
            ctx.cwd if cwd is None else cwd,
            {**ctx.env, **run.request.exec_env.get(self.name, {}), **dict(env or {})},
            timeout,
        )

    async def start_process(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        uid: int | None = None,
        gid: int | None = None,
    ) -> Process:
        args = _args(argv, 1, env)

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
                    return await manager.platform.start_process(
                        handle, self._spec(run, args, None, cwd, env, uid, gid), attempt=attempt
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

    async def read_file(self, path: str) -> bytes:
        async def call(manager: Manager) -> bytes:
            async def read(run: Run) -> bytes:
                assert run.ready is not None
                data = await manager.platform.read_file(run.ready.handles[self.name], path)
                if len(data) > MAX_TRANSFER_BYTES:
                    raise ValueError("file exceeds transfer limit")
                return data

            return await manager.operation(self._env.id, self.name, read)

        return await self._env._client._call(call)

    async def write_file(self, path: str, data: bytes, *, mode: int = 0o644) -> None:
        if len(data) > MAX_TRANSFER_BYTES or not 0 <= mode <= 0o777:
            raise ValueError("invalid file size or mode")

        async def call(manager: Manager) -> None:
            async def write(run: Run) -> None:
                assert run.ready is not None
                ctx = run.plan.units[self.name].context
                await manager.platform.write_file(
                    run.ready.handles[self.name], path, data, mode=mode, uid=ctx.uid, gid=ctx.gid
                )

            await manager.operation(self._env.id, self.name, write)

        await self._env._client._call(call)

    async def upload_file(self, source: str | Path, target: str) -> None:
        path = Path(source)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_TRANSFER_BYTES:
            raise ValueError("upload requires a regular file within the transfer limit")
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
        """Copy a directory into the sandbox; `uid`/`gid` default to the service's own identity.

        Files placed for another identity to use, such as a non-root Actor's Skills, are
        unpacked as root: the service's identity may not write where they go, as with `docker cp`.
        A tree unpacked as root is then made readable by every identity: extraction keeps the
        package's modes, and one checked out under a restrictive umask hides its files from the
        identity they are for.
        """
        data = await owned_io(pack_dir, Path(source))
        temporary = await self._temporary_path()
        try:
            await self.write_file(temporary, data, mode=0o600)
            _success(await self.exec(["/.flotilla/bin/busybox", "mkdir", "-p", target], uid=uid, gid=gid))
            _success(
                await self.exec(["/.flotilla/bin/busybox", "tar", "-xf", temporary, "-C", target], uid=uid, gid=gid)
            )
            if uid == 0:
                _success(await self.exec(["/.flotilla/bin/busybox", "chmod", "-R", "a+rX", target], uid=0, gid=gid))
        finally:
            await self._remove_temporary(temporary)

    async def download_dir(self, source: str, target: str | Path, *, exclude: Sequence[str] = ()) -> None:
        temporary = await self._temporary_path()
        try:
            flags = [f"--exclude={pattern}" for pattern in exclude]
            _success(await self.exec(["/.flotilla/bin/busybox", "tar", *flags, "-cf", temporary, "-C", source, "."]))
            data = await self.read_file(temporary)
            skipped = await owned_io(unpack_dir, data, Path(target))
            if skipped:
                log.warning(
                    "%s: skipped %d links or special files under %s: %s",
                    self.name,
                    len(skipped),
                    source,
                    ", ".join(skipped[:20]),
                )
        finally:
            await self._remove_temporary(temporary)

    async def _temporary_path(self) -> str:
        async def call(manager: Manager) -> str:
            unit = manager.get(self._env.id, self.name).plan.units[self.name]
            return volumes.scratch_dir(unit, manager.cfg.transfer.scratch_dir)

        directory = await self._env._client._call(call)
        return f"{directory}/flotilla-{uuid.uuid4().hex}.tar"

    async def _remove_temporary(self, path: str) -> None:
        # Environment release also removes its private /tmp; cleanup cannot mask the transfer error.
        with suppress(Exception):
            await self.exec(["/.flotilla/bin/busybox", "rm", "-f", path])


class Process:
    def __init__(self, service: Service, pid: str) -> None:
        self.service = service
        self.id = pid

    async def status(self) -> ProcessStatus:
        service = self.service

        async def call(manager: Manager) -> ProcessStatus:
            async def get(run: Run) -> ProcessStatus:
                assert run.ready is not None
                result = await manager.platform.process_status(run.ready.handles[service.name], self.id)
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


def _success(result: ExecResult) -> None:
    if result.exit_code != 0 or result.timed_out:
        raise RuntimeError(f"file transfer command failed: {result.stderr[:1024]!r}")
