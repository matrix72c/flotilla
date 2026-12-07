"""Public API for running Compose task directories on sandbox platforms."""

from __future__ import annotations

from flotilla._version import __version__
from flotilla.client import Flotilla
from flotilla.compose.plan_task import EnvironmentResources
from flotilla.config import PlatformConfig
from flotilla.flow.harness import ActorReport, ActorService, Harness, HarnessCapabilities
from flotilla.flow.run import Group, Plan, Refused, RunConfig
from flotilla.flow.verdict import Verdict
from flotilla.models.platform import (
    CommandBusy,
    ErrorCategory,
    ExecOutcomeUnknown,
    ExecResult,
    FlotillaError,
    ProcessStatus,
    SharedVolume,
)
from flotilla.models.task import ActorSpec
from flotilla.runtime.environment import Process
from flotilla.runtime.types import CleanupError, CleanupReport, RuntimeEvent

__all__ = [
    "ActorReport",
    "ActorService",
    "ActorSpec",
    "CleanupError",
    "CleanupReport",
    "CommandBusy",
    "EnvironmentResources",
    "ErrorCategory",
    "ExecOutcomeUnknown",
    "ExecResult",
    "Flotilla",
    "FlotillaError",
    "Group",
    "Harness",
    "HarnessCapabilities",
    "Plan",
    "PlatformConfig",
    "Process",
    "ProcessStatus",
    "Refused",
    "RunConfig",
    "RuntimeEvent",
    "SharedVolume",
    "Verdict",
    "__version__",
]
