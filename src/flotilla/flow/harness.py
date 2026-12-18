"""The harness boundary: what drives one Actor's agent process, and the service handle it gets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from flotilla.models.platform import ExecResult, SharedVolume
from flotilla.models.task import ActorSpec
from flotilla.platform.fileroot import FileStat
from flotilla.runtime.environment import Process, Service

#: `budget`: the Actor's own budget was spent, one the flow does not measure (the harness's
#: `budget_exhausted`, see `Harness.run`); like `timeout`, the run goes on to be graded.
EndReason = Literal["completed", "max_turns", "failed", "timeout", "budget"]


@dataclass(frozen=True)
class HarnessCapabilities:
    """What a harness can give an Actor; planning refuses an Actor that asks for more."""

    skills: bool = False
    mcp_transports: frozenset[str] = frozenset()  # "stdio", "sse", "streamable-http"
    mcp_headers: bool = False
    #: Declarative only: planning does not refuse an Actor with a trajectory for a harness without it;
    #: such a harness fails when it starts.
    trajectory: bool = False


@dataclass(frozen=True)
class ActorReport:
    reason: EndReason
    duration_sec: float


class ActorService:
    """The service an Actor runs in, as its harness sees it: that service's files and execution, nothing else.

    Paths are absolute paths in the service. `uid`/`gid` default to the service's own identity; a harness passes
    the Actor's (`actor.user`, already `uid:gid`). Every process started here is the flow's to stop when the
    Actor's time is up.
    """

    def __init__(self, service: Service) -> None:
        self._service = service
        self._processes: list[Process] = []
        self.name = service.name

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
        """Run `argv` to its end, no shell; `timeout` defaults to the deployment's `runtime.exec_default_timeout_s`."""
        return await self._service.exec(argv, timeout=timeout, cwd=cwd, env=env, uid=uid, gid=gid)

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
        """Start `argv` in the background, no shell. `stdin` is a file it reads its input from; `stdout` and
        `stderr` are files its output goes to, created or truncated. Each is opened as the process's identity;
        a missing `stdin` ends the process before it runs."""
        process = await self._service.start_process(
            argv, cwd=cwd, env=env, uid=uid, gid=gid, stdin=stdin, stdout=stdout, stderr=stderr
        )
        self._processes.append(process)
        return process

    async def mkdir(self, path: str, *, mode: int = 0o755, uid: int | None = None, gid: int | None = None) -> None:
        """`mkdir -p` as `uid`/`gid`: the directories it creates are theirs; one that exists is left as it is."""
        await self._service.mkdir(path, mode=mode, uid=uid, gid=gid)

    async def stat(self, path: str, *, follow: bool = False) -> FileStat | None:
        """What is at `path`, or None when nothing is; `follow` looks through a link."""
        return await self._service.stat(path, follow=follow)

    async def identity(self, user: str) -> tuple[int, int]:
        """`user` (`name`, `uid`, optionally `:group`) as `uid:gid`, by Docker's rules against the image's own
        `/etc/passwd` and `/etc/group`."""
        return await self._service.identity(user)

    async def read_file(self, path: str) -> bytes:
        return await self._service.read_file(path)

    async def write_file(
        self, path: str, data: bytes, *, mode: int = 0o644, uid: int | None = None, gid: int | None = None
    ) -> None:
        """Write one file as `uid`/`gid`, defaulting to the service's identity; the parent must exist."""
        await self._service.write_file(path, data, mode=mode, uid=uid, gid=gid)

    async def upload_file(self, source: str | Path, target: str) -> None:
        await self._service.upload_file(source, target)

    async def download_file(self, source: str, target: str | Path) -> None:
        await self._service.download_file(source, target)

    async def upload_dir(
        self, source: str | Path, target: str, *, uid: int | None = None, gid: int | None = None
    ) -> None:
        """Copy a local directory in, owned by `uid`/`gid`; a tree placed as root is made readable by everyone."""
        await self._service.upload_dir(source, target, uid=uid, gid=gid)

    async def download_dir(self, source: str, target: str | Path, *, exclude: Sequence[str] = ()) -> None:
        """Fetch a directory by Harbor's rules: links inside it are kept, the rest are skipped and logged."""
        await self._service.download_dir(source, target, exclude=exclude)


class Harness(Protocol):
    capabilities: HarnessCapabilities
    #: Read-only runtime layers the flow mounts into each service this harness runs an Actor in.
    mounts: Sequence[SharedVolume]

    async def run(self, actor: ActorSpec, service: ActorService, out: Path) -> ActorReport:
        """Register the Actor's Skills and MCP servers, start its process and wait for it to end.

        `actor` has placeholders substituted and `user` as `uid:gid`; Skills are already in
        `skills_dir`. Trajectory files go to `out`. The flow enforces `actor.timeout_sec`: at the limit
        it cancels this call and stops every process started through `service`, and records the end
        as `timeout`; a harness returns `completed`, `max_turns` or `failed`. A process that never
        started, a stop that cannot be confirmed and any platform error are raised, not reported as
        `failed`.

        A harness that measures a budget of its own may expose `budget_exhausted`, an `asyncio.Event`
        it sets once that budget is spent: the flow then ends the Actor as `budget`, by the path of
        `timeout` -- whichever of the event, the limit and this call comes first. A harness whose
        Actor ended on its own after that event may also return `budget` itself.
        """
        ...
