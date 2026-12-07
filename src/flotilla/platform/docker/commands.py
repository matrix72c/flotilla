"""Commands in a Docker container: Docker exec, wrapped so it runs exactly the argv, identity, cwd and environment
asked for, and stopped with everything it started.

Every command runs through the container's BusyBox. `wrap_argv` clears the environment Docker exec merges in
(the image's and the container's) and brings back only the requested one. Before that, the wrapper writes its
own process ID to `RUN_DIR/<token>.pid`: an exec process is the leader of its own session, so that ID names the
session of everything the command starts, which is how a stop reaches the whole tree (`pkill -s`) and how it is
confirmed (`pgrep -s` finds nothing, and Docker reports the exec ended). A background command's combined output
goes to `RUN_DIR/<token>.out`.

No command of the backend's own has more privilege than the container: the root ones run as uid 0 with the
container's capabilities, and a stop signals, and reads the output of, a command as that command's own identity,
which needs no capability at all. A process that changed identity cannot be signalled that way; its stop is then
unconfirmed, which gives the environment up.

A command's ID is `<exec ID>.<token>.<uid>.<gid>`: everything the status, the output and a stop need, so any
client can address a command another started.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from urllib.parse import quote

from flotilla.platform.base import (
    Clock,
    ErrorCategory,
    ExecAttempt,
    ExecOutcomeUnknown,
    ExecResult,
    FlotillaError,
    ProcessSpec,
    ProcessStatus,
)
from flotilla.platform.docker.api import Demux, DockerApi, container_path, single_member
from flotilla.platform.pacing import Gated
from flotilla.platform.toolkit import BUSYBOX, check_env_keys, env_aliases, redirections, wrap_argv

RUN_DIR = "/.flotilla/run"  # sticky and world-writable like /tmp: every identity writes its own pid and output
ROOT_PATH = "PATH=/usr/sbin:/usr/bin:/sbin:/bin"
#: Bound on the daemon's own short requests a stop and a status read make (`pkill`, `pgrep`, `tail`).
PLAIN_TIMEOUT_S = 30.0
#: How long Docker may take to report an exec ended once its output stream closed.
EXIT_REPORT_S = 5.0
POLL_S = 0.1


@dataclass(frozen=True)
class CommandId:
    exec_id: str
    token: str
    uid: int
    gid: int

    def __str__(self) -> str:
        return f"{self.exec_id}.{self.token}.{self.uid}.{self.gid}"

    @classmethod
    def parse(cls, text: str) -> CommandId | None:
        parts = text.split(".")
        if len(parts) != 4 or not all(part.isalnum() for part in parts) or not all(p.isdigit() for p in parts[2:]):
            return None
        return cls(parts[0], parts[1], int(parts[2]), int(parts[3]))


def signal_name(signal: str) -> str:
    """`SIGTERM`, `TERM` or `15` as BusyBox `kill` takes it."""
    name = signal.strip().upper()
    return name[3:] if name.startswith("SIG") else name


async def within[T](clock: Clock, seconds: float, work: Awaitable[T]) -> T:
    """`work`'s result, or `TimeoutError` once `seconds` pass first (on the injected clock)."""
    task = asyncio.ensure_future(work)
    timer = asyncio.ensure_future(clock.sleep(seconds))
    try:
        await asyncio.wait({task, timer}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            return task.result()
        raise TimeoutError
    finally:
        task.cancel()
        timer.cancel()
        await asyncio.gather(task, timer, return_exceptions=True)


async def _budget(clock: Clock, sent: asyncio.Event, seconds: float) -> None:
    """Return once `seconds` have passed, or `seconds` after `sent` is set if that comes first."""
    sleeper = asyncio.ensure_future(clock.sleep(seconds))
    waiter = asyncio.ensure_future(sent.wait())
    try:
        await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if not sent.is_set():
            return
        sleeper.cancel()
        await clock.sleep(seconds)
    finally:
        sleeper.cancel()
        waiter.cancel()
        await asyncio.gather(sleeper, waiter, return_exceptions=True)


class Commands:
    """Foreground and background commands, their status and output, and confirmed stops, in any container."""

    def __init__(
        self, api: DockerApi, clock: Clock, gate: Gated, *, output_limit: int, confirm_timeout_s: float
    ) -> None:
        self._api = api
        self._clock = clock
        self._gate = gate
        self._output_limit = output_limit
        self._confirm_timeout_s = confirm_timeout_s

    # Foreground

    async def exec(self, iid: str, proc: ProcessSpec, *, attempt: ExecAttempt | None = None) -> ExecResult:
        """Run `proc` and return its result. `proc.timeout_s` bounds the wait before it is sent, then starts again
        as its deadline; past that the command is stopped and confirmed (`timed_out=True`), or the outcome is
        unknown."""
        if proc.timeout_s is None:
            raise ValueError("exec requires ProcessSpec.timeout_s (only a timeout can end a foreground command)")
        attempt = attempt if attempt is not None else ExecAttempt()
        sent = asyncio.Event()
        work = asyncio.ensure_future(self._foreground(iid, proc, attempt, sent))
        timer = asyncio.ensure_future(_budget(self._clock, sent, proc.timeout_s))
        try:
            await asyncio.wait({work, timer}, return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                return work.result()
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            if not attempt.sent:
                raise FlotillaError("command expired before sending", category=ErrorCategory.CAPACITY, retryable=True)
            if attempt.command_id is not None and await self.stop(
                iid, attempt.command_id, timeout=self._confirm_timeout_s
            ):
                return ExecResult(-1, b"", b"", timed_out=True)
            raise ExecOutcomeUnknown("command deadline exceeded; stop unconfirmed", command_id=attempt.command_id)
        finally:
            work.cancel()
            timer.cancel()
            await asyncio.gather(work, timer, return_exceptions=True)

    async def _foreground(self, iid: str, proc: ProcessSpec, attempt: ExecAttempt, sent: asyncio.Event) -> ExecResult:
        await self._gate.acquire()
        try:
            command = await self._create(iid, proc, background=False)
            attempt.command_id = str(command)
            attempt.sent = True
            sent.set()
            output = Demux(self._output_limit)
            try:
                async with self._api.stream(
                    f"/exec/{command.exec_id}/start", "start exec", json_body={"Detach": False, "Tty": False}
                ) as response:
                    async for chunk in response.aiter_bytes():
                        if not output.feed(chunk):
                            raise ExecOutcomeUnknown(
                                "command output exceeds the configured limit", command_id=attempt.command_id
                            )
                exit_code = await self._exit_code(command)
            except ExecOutcomeUnknown:
                raise
            except FlotillaError as exc:
                if exc.category is ErrorCategory.TRANSIENT:
                    raise ExecOutcomeUnknown("command response was lost", command_id=attempt.command_id) from None
                raise  # the daemon refused to start it: the container is gone or not running
            return ExecResult(exit_code, bytes(output.stdout), bytes(output.stderr))
        finally:
            self._gate.release()

    async def _exit_code(self, command: CommandId) -> int:
        deadline = self._clock.monotonic() + EXIT_REPORT_S
        while True:
            status = await self._inspect(command)
            if not status.found:
                raise ExecOutcomeUnknown("command record was lost", command_id=str(command))
            if not status.running and status.exit_code is not None:
                return status.exit_code
            if self._clock.monotonic() >= deadline:
                raise ExecOutcomeUnknown("command ended without an exit code", command_id=str(command))
            await self._clock.sleep(POLL_S)

    # Background

    async def spawn(self, iid: str, proc: ProcessSpec, *, attempt: ExecAttempt | None = None) -> str:
        attempt = attempt if attempt is not None else ExecAttempt()
        await self._gate.acquire()
        try:
            command = await self._create(iid, proc, background=True)
            attempt.command_id = str(command)
            attempt.sent = True
            try:
                await self._api.request(
                    "POST",
                    f"/exec/{command.exec_id}/start",
                    "start exec",
                    json_body={"Detach": True, "Tty": False},
                    ok=(200,),
                )
            except FlotillaError as exc:
                if exc.category is ErrorCategory.TRANSIENT:
                    raise ExecOutcomeUnknown("background start outcome is unknown", command_id=str(command)) from None
                raise
            return str(command)
        finally:
            self._gate.release()

    async def status(self, command_id: str) -> ProcessStatus:
        command = CommandId.parse(command_id)
        if command is None:
            return ProcessStatus(found=False, running=False, exit_code=None)
        return await self._inspect(command)

    async def output(self, iid: str, command_id: str, *, nbytes: int) -> bytes:
        """The last `nbytes` of a background command's combined output; none when it wrote none."""
        command = CommandId.parse(command_id)
        if command is None or nbytes <= 0:
            return b""
        result = await self.plain(
            iid, (BUSYBOX, "tail", "-c", str(nbytes), f"{RUN_DIR}/{command.token}.out"), as_=command
        )
        return result.stdout if result.exit_code == 0 else b""

    # Stopping

    async def stop(
        self, iid: str, command_id: str, *, timeout: float, signal: str = "KILL", grace: float = 0.0
    ) -> bool:
        """Send `signal` to the command's whole session, `KILL` after `grace`, and return once nothing of it runs.
        False when that cannot be confirmed within `grace + timeout`: its record is gone, or it outlives the wait."""
        command = CommandId.parse(command_id)
        if command is None:
            return False
        deadline = self._clock.monotonic() + grace + timeout
        pid: int | None = None
        signalled_at: float | None = None
        killed = signal_name(signal) in ("KILL", "9")
        try:
            while self._clock.monotonic() < deadline:
                status = await self._inspect(command)
                if not status.found:
                    return False
                if pid is None:
                    pid = await self._pid(iid, command.token)
                alive = status.running or (pid is not None and await self._session_alive(iid, command, pid))
                if not alive:
                    return True
                now = self._clock.monotonic()
                if pid is not None and signalled_at is None:
                    await self._kill(iid, command, pid, signal)
                    signalled_at = now
                elif pid is not None and not killed and signalled_at is not None and now >= signalled_at + grace:
                    await self._kill(iid, command, pid, "KILL")
                    killed = True
                await self._clock.sleep(POLL_S)
        except FlotillaError:
            return False
        return False

    async def _pid(self, iid: str, token: str) -> int | None:
        """The session the command's wrapper recorded; None until it has."""
        try:
            data = await self._api.get_archive(iid, f"{RUN_DIR}/{token}.pid", limit=64 * 1024)
        except FlotillaError as exc:
            if exc.category is ErrorCategory.NOT_FOUND:
                return None
            raise
        member = single_member(data, "pid file")
        try:
            pid = int((member.data or b"").strip())
        except ValueError:
            return None
        return pid if pid > 1 else None  # 1 is the container's init: a pid file naming it was not written by us

    async def _session_alive(self, iid: str, command: CommandId, pid: int) -> bool:
        result = await self.plain(iid, (BUSYBOX, "pgrep", "-s", str(pid)), as_=command)
        return result.exit_code == 0

    async def _kill(self, iid: str, command: CommandId, pid: int, signal: str) -> None:
        await self.plain(iid, (BUSYBOX, "pkill", f"-{signal_name(signal)}", "-s", str(pid)), as_=command)

    async def plain(
        self,
        iid: str,
        argv: Sequence[str],
        *,
        as_: CommandId | None = None,
        timeout_s: float = PLAIN_TIMEOUT_S,
    ) -> ExecResult:
        """One of the backend's own short commands, unwrapped and ungated so a stop can always be sent; bounded
        locally, never stopped remotely (it is BusyBox reading or signalling processes). As root with the
        container's own capabilities, or as the identity of command `as_`."""
        body = {
            "Cmd": list(argv),
            "User": "0:0" if as_ is None else f"{as_.uid}:{as_.gid}",
            "Env": [ROOT_PATH],
            "AttachStdout": True,
            "AttachStderr": True,
        }

        async def run() -> ExecResult:
            created = await self._api.json(
                "POST", f"{container_path(iid)}/exec", "create exec", json_body=body, ok=(201,)
            )
            command = CommandId(_exec_id(created), "plain", 0, 0)
            output = Demux(self._output_limit)
            async with self._api.stream(
                f"/exec/{command.exec_id}/start", "start exec", json_body={"Detach": False, "Tty": False}
            ) as response:
                async for chunk in response.aiter_bytes():
                    output.feed(chunk)
            return ExecResult(await self._exit_code(command), bytes(output.stdout), bytes(output.stderr))

        try:
            return await within(self._clock, timeout_s, run())
        except TimeoutError:
            raise FlotillaError(
                f"{argv[1] if len(argv) > 1 else argv[0]} did not finish within {timeout_s:.0f}s",
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            ) from None

    # Docker exec

    async def _create(self, iid: str, proc: ProcessSpec, *, background: bool) -> CommandId:
        """Create the exec; nothing runs until it is started."""
        check_env_keys(proc.env)
        token = secrets.token_hex(8)
        redirects = (f" >{RUN_DIR}/{token}.out 2>&1" if background else "") + redirections(proc)
        inner = wrap_argv(proc.argv, list(proc.env), redirects)
        aliases = env_aliases(list(proc.env))
        body = {
            "Cmd": [BUSYBOX, "sh", "-c", f'echo $$ >{RUN_DIR}/{token}.pid && exec "$@"', "flotilla", *inner],
            "Env": [f"{aliases[key]}={value}" for key, value in proc.env.items()],
            "User": f"{proc.uid}:{proc.gid}",
            "WorkingDir": proc.cwd,
            "AttachStdout": not background,
            "AttachStderr": not background,
        }
        # `quiet`: the daemon's message about a refused exec may quote the environment it was given.
        created = await self._api.json(
            "POST", f"{container_path(iid)}/exec", "create exec", json_body=body, ok=(201,), quiet=True
        )
        return CommandId(_exec_id(created), token, proc.uid, proc.gid)

    async def _inspect(self, command: CommandId) -> ProcessStatus:
        try:
            info = await self._api.json("GET", f"/exec/{quote(command.exec_id, safe='')}/json", "inspect exec")
        except FlotillaError as exc:
            if exc.category is ErrorCategory.NOT_FOUND:
                return ProcessStatus(found=False, running=False, exit_code=None)
            raise
        if not isinstance(info, dict) or not isinstance(info.get("Running"), bool):
            raise FlotillaError(
                "docker inspect exec: malformed answer", category=ErrorCategory.TRANSIENT, retryable=True
            )
        if info["Running"]:
            return ProcessStatus(found=True, running=True, exit_code=None)
        code = info.get("ExitCode")
        if code is None:  # created, never started
            return ProcessStatus(found=True, running=True, exit_code=None)
        error = "the process did not start" if info.get("Pid") == 0 else None
        return ProcessStatus(found=True, running=False, exit_code=int(code), error=error)


def _exec_id(created: object) -> str:
    value = created.get("Id") if isinstance(created, dict) else None
    if not isinstance(value, str) or not value.isalnum():
        raise FlotillaError("docker create exec: answer has no ID", category=ErrorCategory.TRANSIENT, retryable=True)
    return value
