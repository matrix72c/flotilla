"""The harness boundary: what drives one Actor's agent process."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from flotilla.models.platform import SharedVolume
from flotilla.models.task import ActorSpec
from flotilla.runtime.environment import Service

EndReason = Literal["completed", "max_turns", "failed", "timeout"]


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


class Harness(Protocol):
    capabilities: HarnessCapabilities
    #: Read-only runtime layers the flow mounts into each service this harness runs an Actor in.
    mounts: Sequence[SharedVolume]

    async def run(self, actor: ActorSpec, service: Service, out: Path) -> ActorReport:
        """Register the Actor's Skills and MCP servers, start its process and wait for it to end.

        `actor` has placeholders substituted and `user` as `uid:gid`; Skills are already in
        `skills_dir`. Trajectory files go to `out`. The flow enforces `actor.timeout_sec`: at the limit
        it cancels this call and stops every process started through `service`, and records the end
        as `timeout`; a harness returns `completed`, `max_turns` or `failed`. A process that never
        started, a stop that cannot be confirmed and any platform error are raised, not reported as
        `failed`.
        """
        ...
