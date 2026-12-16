"""Check a set of tasks without creating anything: plan every task and report what fails.

Each task goes through `Flotilla.plan`, the step every run takes before it opens anything, then the same
checks its uploads face at transfer time. This reads the task directory and each image's config from the
registry, and touches no sandbox. That makes it the cheap gate: a dataset of 60k tasks with 1% malformed is
600 runs that fail partway through, and finding them costs minutes here instead of GPU hours.

It also warms the client's image-config cache, because planning is what fills it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from flotilla.client import Flotilla
from flotilla.compose.task import find_tasks
from flotilla.compose.verifier import resolve_verifier_environment
from flotilla.flow.run import Refused, RunConfig
from flotilla.models.harbor import TaskFileFilter, TaskPaths, selected_directory
from flotilla.platform.fileroot import scan_tree


@dataclass(frozen=True)
class TaskReport:
    """One task's outcome. `planned` is the whole claim: it would open as described."""

    task: str
    planned: bool
    #: The services of the group the Actors run in.
    services: tuple[str, ...] = ()
    #: Every Compose field the dialect kept with a remark.
    warnings: tuple[str, ...] = ()
    #: Why planning failed, when it did, and whose the failure is (`task`, `harness`, `platform`, `flow`).
    error: str = ""
    origin: str = ""

    def to_json(self) -> dict[str, object]:
        data: dict[str, object] = {"task": self.task, "planned": self.planned}
        if self.services:
            data["services"] = list(self.services)
        if self.warnings:
            data["warnings"] = list(self.warnings)
        if self.error:
            data["error"] = self.error
            data["origin"] = self.origin
        return data


def inspect_source(client: Flotilla, task_dir: Path, config: RunConfig) -> TaskReport:
    """Plan one task and check its uploads. Never raises: a bad task is a report, not an exception."""
    key = str(task_dir)
    location = ""
    try:
        plan = client.plan(task_dir, config)
        limit = client._config.platform_capabilities().max_transfer_bytes
        # A separate verifier group built from the task's environment uploads the same sources as the run group.
        sources = {
            str(source): group.trial.task_dir / source
            for group in plan.groups
            for source in (
                *(upload.source for unit in group.trial.units.values() for upload in unit.uploads),
                *(volume.copy_from for volume in group.trial.volumes),
            )
            if source is not None
        }
        for name, source in sources.items():
            location = f"{name}: "
            scan_tree(source, limit)
        if plan.definition.verify is None:
            location = "tests: "
            paths = TaskPaths(plan.definition.path)
            separate = resolve_verifier_environment(plan.definition.config, paths)
            if separate is None or not separate.bundled_tests:
                files = TaskFileFilter(paths.task_dir)
                files.require_included(paths.test_path)
                selection = files.select(paths.tests_dir)
                if selection.relative_paths:
                    with selected_directory(selection) as staged:
                        scan_tree(staged, limit)
    except Refused as exc:
        return TaskReport(task=key, planned=False, error=str(exc), origin=exc.origin)
    except (ValueError, OSError) as exc:
        return TaskReport(task=key, planned=False, error=f"{location}{type(exc).__name__}: {exc}", origin="task")
    warnings = tuple(
        warning if group is plan.run else f"verifier: {warning}" for group in plan.groups for warning in group.warnings
    )
    return TaskReport(task=key, planned=True, services=tuple(sorted(plan.run.services)), warnings=warnings)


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
