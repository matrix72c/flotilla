"""Public API for running Compose task directories on sandbox platforms."""

from __future__ import annotations

from flotilla._version import __version__
from flotilla.compose.plan_task import EnvironmentResources
from flotilla.deployment import Deployment, TaskValidation
from flotilla.models.plan import TrialPlan
from flotilla.models.platform import (
    CommandBusy,
    ErrorCategory,
    ExecOutcomeUnknown,
    ExecResult,
    FlotillaError,
    ProcessStatus,
)
from flotilla.runtime.client import Flotilla
from flotilla.runtime.environment import Environment, Process, Service
from flotilla.runtime.types import CleanupError, CleanupReport, EnvironmentInfo, OpenOptions, RuntimeEvent, ServiceInfo

__all__ = [
    "CleanupError",
    "CleanupReport",
    "CommandBusy",
    "Deployment",
    "Environment",
    "EnvironmentInfo",
    "EnvironmentResources",
    "ErrorCategory",
    "ExecOutcomeUnknown",
    "ExecResult",
    "Flotilla",
    "FlotillaError",
    "OpenOptions",
    "Process",
    "ProcessStatus",
    "RuntimeEvent",
    "Service",
    "ServiceInfo",
    "TaskValidation",
    "TrialPlan",
    "__version__",
]
