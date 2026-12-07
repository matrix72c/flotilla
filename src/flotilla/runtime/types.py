"""Immutable values crossing the caller/background-loop boundary."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from flotilla.core.reaper import CleanupRecord
from flotilla.models.plan import TrialPlan
from flotilla.models.platform import SharedVolume


@dataclass(frozen=True)
class RunRequest:
    """One environment to open: the trial to create, plus what is still the caller's to choose.

    The plan already carries resources, mounts and the group's egress, because resolving those is
    part of planning the task. What stays here is what a single run decides: how to be identified,
    what the agent process sees, and how long the environment may live.
    """

    plan: TrialPlan
    request_id: str
    exec_env: dict[str, dict[str, str]] = field(default_factory=dict, repr=False)
    lifetime: float | None = None

    def __post_init__(self) -> None:
        if not self.request_id:
            raise ValueError("request_id must be nonempty")


@dataclass(frozen=True)
class RuntimeEvent:
    """Small diagnostic record: no argv, output, environment values or credentials."""

    kind: str
    environment_id: str
    request_id: str
    task: str  # the task slug, for correlating records of one environment
    elapsed_s: float = 0
    service: str | None = None
    category: str | None = None
    attempt_id: str | None = None
    command_id: str | None = None


@dataclass(frozen=True)
class ServiceInfo:
    name: str
    instance_id: str
    image: str
    cwd: str
    cpu: str
    memory: str


@dataclass(frozen=True)
class EnvironmentInfo:
    environment_id: str
    request_id: str
    task: str
    agent_service: str | None  # None: the trial has several units and no unit "the task" addresses
    services: tuple[ServiceInfo, ...]
    timings: tuple[tuple[str, float], ...]
    state: str


@dataclass(frozen=True)
class CleanupReport:
    launch_id: str
    cleaned: int
    remaining: tuple[CleanupRecord, ...] = ()
    uncertain: bool = False

    @property
    def clean(self) -> bool:
        return not (self.remaining or self.uncertain)


class CleanupError(RuntimeError):
    def __init__(self, report: CleanupReport) -> None:
        self.report = report
        super().__init__(f"launch {report.launch_id}: cleanup incomplete; inspect .report")


@dataclass(frozen=True)
class OpenOptions:
    """What one open decides beyond its plan: identity, the Actor's environment, size overrides and lifetime."""

    request_id: str | None = None
    startup_timeout: float | None = None
    lifetime: float | None = None
    exec_env: dict[str, dict[str, str]] = field(default_factory=dict, repr=False)
    resources: dict[str, dict[str, str]] = field(default_factory=dict)
    #: Compose interpolation values for this one task.
    parameters: dict[str, str] = field(default_factory=dict)
    # Caller-owned, read-only directories relative to the deployment's shared root, by service.
    external_mounts: dict[str, tuple[SharedVolume, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for value in (self.startup_timeout, self.lifetime):
            if value is not None:
                require_timeout(value)
        if self.request_id == "":
            raise ValueError("request_id must be nonempty")


def require_timeout(value: float, name: str = "timeout") -> None:
    """The one check every caller-supplied duration passes through."""
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")
