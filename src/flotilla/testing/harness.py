"""A scripted Actor on a real service handle backed by the fake platform."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from flotilla.flow.harness import ActorReport, ActorService, EndReason, HarnessCapabilities
from flotilla.models.platform import SharedVolume
from flotilla.models.task import ActorSpec
from flotilla.platform.base import Clock
from flotilla.testing.platform import FakePlatform


@dataclass(frozen=True)
class Write:
    path: str
    data: bytes


@dataclass(frozen=True)
class Command:
    service: str
    argv: tuple[str, ...]


@dataclass(frozen=True)
class WaitFor:
    condition: Callable[[], bool]


@dataclass(frozen=True)
class Sleep:
    seconds: float


# None leaves the process running until the flow cancels the Actor at its timeout.
type Step = Write | Command | WaitFor | Sleep | EndReason | None


class ScriptedHarness:
    def __init__(
        self,
        scripts: Mapping[str, Sequence[Step]],
        platform: FakePlatform,
        *,
        capabilities: HarnessCapabilities,
        mounts: Sequence[SharedVolume] = (),
        clock: Clock | None = None,
        budget_exhausted: asyncio.Event | None = None,
    ) -> None:
        self.scripts = scripts
        self.platform = platform
        self.clock = clock or platform.clock
        self.capabilities = capabilities
        self.mounts = mounts
        self.budget_exhausted = budget_exhausted  # what the flow ends the Actor on (Harness.run)
        self.received: list[ActorSpec] = []

    async def run(self, actor: ActorSpec, service: ActorService, out: Path) -> ActorReport:
        self.received.append(actor)
        # The Actor reaches the task's other services over the network; a script stands in for that through the
        # environment behind its handle.
        env = service._service._env
        iid = next(s.instance_id for s in (await env.info()).services if s.name == service.name)
        uid, gid = map(int, actor.user.split(":")) if actor.user else (None, None)
        process = await service.start_process(["scripted-actor"], uid=uid, gid=gid, env=actor.env, cwd=actor.workdir)
        started = self.clock.monotonic()

        async def play() -> EndReason:
            for step in self.scripts[actor.name]:
                match step:
                    case Write(path, data):
                        await service.write_file(path, data)
                    case Command(target, argv):
                        await env.service(target).exec(argv)
                    case WaitFor(condition):
                        while not condition():
                            await asyncio.sleep(0.001)
                    case Sleep(seconds):
                        await self.clock.sleep(seconds)
                    case None:
                        await asyncio.Event().wait()
                    case reason:
                        return reason
            return "completed"

        try:
            reason = await play()
            self.platform.finish_process(iid, process.id, 1 if reason == "failed" else 0)
        finally:
            await process.stop()
        await service.write_file("/logs/agent/scripted.log", reason.encode())
        out.mkdir(parents=True, exist_ok=True)
        (out / "scripted.log").write_text(reason)
        return ActorReport(reason, self.clock.monotonic() - started)
