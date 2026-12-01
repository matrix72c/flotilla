"""Check a set of tasks without creating anything: plan every task and report what fails.

Planning is the same code `open` runs -- every environment definition the task declares, the
deployment's agent overlay, and the same admission list the manager enforces -- so a task that
plans here is one that will open there. It reads the task directory and each image's config
from the registry, and touches no sandbox. That makes it the cheap gate: a dataset of 60k tasks
with 1% malformed is 600 runs that fail partway through, and finding them costs minutes here
instead of GPU hours.

It also warms the image-config cache, because planning is what fills it.

The offline findings about the task's own files live here too (`scan`): capability admission
runs on the trial plan in `flotilla.core.admission`, so inspect and `open` cannot disagree;
what is left are the checks that need the task directory itself -- bind sources that exist and
stay confined, and mounts that keep out of flotilla's own paths.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from flotilla.compose.harbor_source import task_environments
from flotilla.compose.layout import classify
from flotilla.compose.model import Finding, Project
from flotilla.compose.paths import confined
from flotilla.compose.plan_task import ImageConfigSource, PlanError
from flotilla.compose.task import TaskError, find_tasks
from flotilla.config import PlatformConfig
from flotilla.core.admission import admission_errors
from flotilla.platform.base import RESERVED_MOUNTS, Capabilities, overlaps
from flotilla.registry import RegistryError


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


__all__ = ["TaskReport", "inspect_source", "scan", "sources_of"]


# Offline findings about the task's own files.


def scan(
    project: Project,
    caps: Capabilities,
    *,
    env_dir: str | None = None,
    extra: Iterable[Finding] = (),
) -> tuple[Finding, ...]:
    """Findings about the task's files. With `env_dir`, check bind sources exist."""
    findings = [*extra, *project.findings]
    if env_dir is not None:
        findings.extend(_input_paths(project, Path(env_dir)))
        findings.extend(_bind_sources(project, env_dir))
    findings.extend(_working_dirs(project))
    findings.extend(_share_conflicts(project))
    return tuple(findings)


def _bind_sources(project: Project, env_dir: str) -> list[Finding]:
    layout = classify(project.services)
    out: list[Finding] = []
    for g in layout.binds:
        for unit, source, target, _ in g.references:
            path = f"services.{unit}.volumes[{target}]"
            full = os.path.join(env_dir, source)
            if not os.path.exists(full):
                # Docker would create an empty directory, but the platform mounts it over the image path the same
                # way: a task whose files were never committed starts with empty tools (or fails outright when the
                # image has a file there) and grades as unsolvable. Refuse so the dataset is fixed instead.
                out.append(
                    Finding(
                        path,
                        "reject",
                        f"bind source {source} does not exist: it would mount as an empty directory",
                    )
                )
    return out


def _share_conflicts(project: Project) -> list[Finding]:
    """Keep task mounts and working directories out of framework-owned paths."""
    out: list[Finding] = []
    for name, svc in project.services.items():
        paths = [m.target for m in svc.volumes] + [m.mount_path for m in svc.tmpfs]
        for p in paths:
            for reserved in RESERVED_MOUNTS:
                if overlaps(p, reserved):
                    out.append(
                        Finding(f"services.{name}", "reject", f"{p} conflicts with the reserved mount point {reserved}")
                    )
        if any(m.target == "/tmp" and m.read_only for m in svc.volumes):
            # Framework file transfers and the platform exec daemon's command logs are written under /tmp.
            out.append(
                Finding(f"services.{name}.volumes[/tmp]", "reject", "/tmp must stay writable; mount it read-write")
            )
        if svc.working_dir and any(
            svc.working_dir == p or svc.working_dir.startswith(p + "/") for p in RESERVED_MOUNTS
        ):
            out.append(
                Finding(f"services.{name}.working_dir", "reject", "working directory conflicts with a reserved mount")
            )
    return out


def _working_dirs(project: Project) -> list[Finding]:
    """Reject working directories the exec channel would not take literally.

    execd expands `$NAME` (an undefined name is refused outright), expands a leading `~` for its own user, and
    resolves a relative path against itself; the rejection is the same one the first exec would raise, moved
    here where it costs nothing.
    """
    out: list[Finding] = []
    for name, svc in project.services.items():
        cwd = svc.working_dir
        if cwd is None:
            continue
        if cwd.startswith("~"):
            why = "starts with ~, which the exec channel expands for its own user"
        elif "$" in cwd:
            why = "contains $, which the exec channel expands as a variable"
        elif not cwd.startswith("/"):
            why = "must be an absolute path; the exec channel resolves a relative one against itself"
        else:
            continue
        out.append(Finding(f"services.{name}.working_dir", "reject", why))
    return out


def _input_paths(project: Project, root: Path) -> list[Finding]:
    out: list[Finding] = []
    for name, service in project.services.items():
        paths = [(f"volumes[{m.target}].source", m.source) for m in service.volumes if m.kind == "bind"]
        for field, relative in paths:
            try:
                confined(root, relative)
            except (ValueError, OSError, RuntimeError) as exc:
                out.append(Finding(f"services.{name}.{field}", "reject", str(exc)))
    return out
