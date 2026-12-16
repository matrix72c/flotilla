"""Validate a dataset by planning and scanning uploads, or by running each task with idle Actors."""

from __future__ import annotations

import asyncio
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from time import monotonic
from uuid import uuid4

from flotilla.client import Flotilla
from flotilla.compose.task import find_tasks
from flotilla.compose.verifier import resolve_verifier_environment
from flotilla.flow.harness import ActorReport, ActorService, HarnessCapabilities
from flotilla.flow.run import Refused, RunConfig
from flotilla.models.harbor import TaskFileFilter, TaskPaths, selected_directory
from flotilla.models.platform import SharedVolume
from flotilla.models.task import ActorSpec
from flotilla.platform.fileroot import scan_tree
from flotilla.runtime.types import RuntimeEvent


@dataclass(frozen=True)
class TaskReport:
    """One task's outcome. `passed` is the whole claim: it would open as described."""

    task: str
    passed: bool
    #: The services of the group the Actors run in.
    services: tuple[str, ...] = ()
    #: Every Compose field the dialect kept with a remark.
    warnings: tuple[str, ...] = ()
    #: Why planning failed, when it did, and whose the failure is (`task`, `harness`, `platform`, `flow`).
    error: str = ""
    origin: str = ""

    def to_json(self) -> dict[str, object]:
        data: dict[str, object] = {"task": self.task, "passed": self.passed}
        if self.services:
            data["services"] = list(self.services)
        if self.warnings:
            data["warnings"] = list(self.warnings)
        if self.error:
            data["error"] = self.error
            data["origin"] = self.origin
        return data


def validate_source(client: Flotilla, task_dir: Path, config: RunConfig) -> TaskReport:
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
        return TaskReport(task=key, passed=False, error=str(exc), origin=exc.origin)
    except (ValueError, OSError) as exc:
        return TaskReport(task=key, passed=False, error=f"{location}{type(exc).__name__}: {exc}", origin="task")
    warnings = tuple(
        warning if group is plan.run else f"verifier: {warning}" for group in plan.groups for warning in group.warnings
    )
    return TaskReport(task=key, passed=True, services=tuple(sorted(plan.run.services)), warnings=warnings)


def sources_of(targets: list[str]) -> list[Path]:
    """What to validate: the task directories below each target, which may itself be one task.

    A run is pointed at a task directory or at a root holding many, and this walks the same
    shape: every directory with a `task.toml` below a target is a task, and a target naming
    none is an error rather than a silent no-op.
    """
    if not targets:
        raise ValueError("name a task directory or a root holding task directories to validate")
    sources: list[Path] = []
    for target in targets:
        path = Path(target).expanduser().absolute()
        found = sorted(find_tasks([path]))
        if not found:
            raise ValueError(f"no task directory below {target}")
        sources.extend(found)
    return sources


@dataclass
class Attempt:
    """One run of a task. A score of zero is still a successful validation."""

    task: str
    attempt: int
    passed: bool = False
    seconds: float = 0.0
    status: str = ""
    phase: str = ""
    origin: str = ""
    reason: str = ""
    rewards: dict[str, float] = field(default_factory=dict)
    environment: str = ""
    stages: dict[str, float] = field(default_factory=dict)

    def to_json(self) -> dict[str, object]:
        return asdict(self)


class IdleHarness:
    capabilities = HarnessCapabilities()
    mounts: Sequence[SharedVolume] = ()

    async def run(self, actor: ActorSpec, service: ActorService, out: Path) -> ActorReport:
        return ActorReport("completed", 0.0)


class Recorder:
    """The client's event thread reports environment openings by run id."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: dict[str, list[RuntimeEvent]] = {}

    def __call__(self, event: RuntimeEvent) -> None:
        if event.kind in ("queued", "prepare", "create", "connect", "start"):
            with self._lock:
                self._events.setdefault(event.request_id, []).append(event)

    def take(self, run_id: str, result: Attempt) -> None:
        with self._lock:
            events = self._events.pop(run_id, [])
        if events:
            result.environment = events[0].environment_id
            result.stages = {event.kind: event.elapsed_s for event in events if event.kind != "queued"}


def _progress(result: Attempt) -> str:
    fields = ["ok" if result.passed else "FAIL", result.task, f"#{result.attempt}", f"{result.seconds:.1f}s"]
    fields.extend(f"{stage}:{seconds:.1f}s" for stage, seconds in result.stages.items())
    fields.extend(f"{name}={value:g}" for name, value in result.rewards.items())
    fields.append(f"env={result.environment}")
    return " ".join(fields)


async def validate_runtime(
    client: Flotilla,
    sources: list[Path],
    config: RunConfig,
    *,
    recorder: Recorder,
    concurrency: int,
    repeat: int,
    progress: Callable[[str], None] | None,
) -> list[Attempt]:
    """Run each task with idle Actors, reporting completion live and returning attempts in input order."""
    limiter = asyncio.Semaphore(concurrency)

    async def run(task: Path, index: int) -> Attempt:
        async with limiter:
            result = Attempt(str(task), index)
            run_id = f"validate-{uuid4().hex}"
            began = monotonic()
            try:
                plan = await asyncio.to_thread(client.plan, task, config)
                run_config = replace(
                    config,
                    run_id=run_id,
                    output_dir=Path(scratch) / run_id,
                    harnesses={actor.name: IdleHarness() for actor in plan.definition.actors},
                )
                verdict = await client.run(task, run_config)
                result.passed = verdict.status == "scored"
                result.status = verdict.status
                result.phase = verdict.phase or ""
                result.origin = verdict.origin or ""
                result.reason = verdict.reason or ""
                result.rewards = dict(verdict.rewards or {})
            except Exception as exc:
                result.reason = f"{type(exc).__name__}: {exc}"
                if isinstance(exc, Refused):
                    result.origin = exc.origin
            result.seconds = monotonic() - began
            recorder.take(run_id, result)
            if progress is not None:
                progress(_progress(result))
                for line in result.reason.splitlines():
                    progress(f"    {line}")
            return result

    with tempfile.TemporaryDirectory(prefix="flotilla-validate-") as scratch:
        return await asyncio.gather(*(run(task, index) for task in sources for index in range(repeat)))


__all__ = ["Attempt", "IdleHarness", "Recorder", "TaskReport", "sources_of", "validate_runtime", "validate_source"]
