"""Check a set of tasks without creating anything: plan every task and report what fails.

Planning is the same code `open` runs -- every environment definition the task declares, the
deployment's agent overlay, and the same admission list the manager enforces -- so a task that
plans here is one that will open there. It reads the task directory and each image's config
from the registry, and touches no sandbox. That makes it the cheap gate: a dataset of 60k tasks
with 1% malformed is 600 runs that fail partway through, and finding them costs minutes here
instead of GPU hours.

It also warms the image-config cache, because planning is what fills it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from flotilla.compose.harbor_source import task_environments
from flotilla.compose.plan_task import ImageConfigSource, PlanError
from flotilla.compose.task import TaskError, find_tasks
from flotilla.config import PlatformConfig
from flotilla.core.admission import admission_errors
from flotilla.registry import RegistryError
from flotilla.scan import scan


@dataclass(frozen=True)
class TaskReport:
    """One task's outcome. `planned` is the whole claim: it would open as described."""

    task: str
    planned: bool
    services: tuple[str, ...] = ()
    #: Every field the dialect refused, as `path: reason`, and every warning it kept.
    rejected: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    #: Why planning failed, when it did. A rejected field is reported above instead.
    error: str = ""

    def to_json(self) -> dict[str, object]:
        data: dict[str, object] = {"task": self.task, "planned": self.planned}
        if self.services:
            data["services"] = list(self.services)
        for name in ("rejected", "warnings"):
            if value := getattr(self, name):
                data[name] = list(value)
        if self.error:
            data["error"] = self.error
        return data


def inspect_source(cfg: PlatformConfig, task_dir: Path, configs: ImageConfigSource) -> TaskReport:
    """Plan one task directory against this deployment. Never raises: a bad task is a report, not an exception."""
    key = str(task_dir)
    caps = cfg.platform_capabilities()
    try:
        definitions = task_environments(task_dir, compose_environment=cfg.runtime_params)
    except (TaskError, ValueError, OSError) as exc:
        return TaskReport(task=key, planned=False, error=f"{type(exc).__name__}: {exc}")

    rejected: list[str] = []
    warnings: list[str] = []
    services: tuple[str, ...] = ()
    for definition in definitions:
        env_name = Path(definition.env_dir).name
        # Findings and errors name their role when the task has more than the main environment.
        tag = "" if env_name == "environment" else f"{env_name}: "
        findings = scan(definition.project, caps, env_dir=str(definition.env_dir), extra=definition.findings)
        rejected.extend(f"{tag}{f.path}: {f.reason}" for f in findings if f.kind == "reject")
        warnings.extend(f"{tag}{f.path}: {f.reason}" for f in findings if f.kind != "reject")
        if env_name == "environment":
            services = tuple(sorted(definition.project.services))
        if rejected:
            continue  # a task already known not to open costs no registry read
        # Only now does anything leave the machine: one registry read per image not already cached.
        try:
            plan = cfg.plan_for(definition, task_dir, configs)
        except (PlanError, RegistryError, ValueError, OSError) as exc:
            return TaskReport(
                task=key,
                planned=False,
                services=services,
                rejected=tuple(rejected),
                warnings=tuple(warnings),
                error=f"{tag}{type(exc).__name__}: {exc}",
            )
        rejected.extend(f"{tag}{error}" for error in admission_errors(plan, caps))
    report = TaskReport(task=key, planned=not rejected, services=services, rejected=tuple(rejected))
    return report if rejected else TaskReport(task=key, planned=True, services=services, warnings=tuple(warnings))


def sources_of(targets: list[str]) -> list[Path]:
    """What to inspect: the task directories below each target, which may itself be one task.

    A run is pointed at a task directory or at a root holding many, and this walks the same
    shape: every directory with a `task.toml` below a target is a task, and a target naming
    none is an error rather than a silent no-op.
    """
    if not targets:
        raise ValueError("name a task directory or a root holding task directories to inspect")
    sources: list[Path] = []
    for target in targets:
        path = Path(target).expanduser().absolute()
        found = sorted(find_tasks([path]))
        if not found:
            raise ValueError(f"no task directory below {target}")
        sources.extend(found)
    return sources


__all__ = ["TaskReport", "inspect_source", "sources_of"]
