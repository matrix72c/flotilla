"""Findings about a task's own files, which planning refuses before anything leaves the process.

Capability admission runs on the trial plan (`flotilla.core.admission`); what is left here are the
checks that need the task directory itself -- bind sources that exist and stay confined, and mounts
and working directories that keep out of Flotilla's own paths and that the exec channel takes literally.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

from flotilla.compose.layout import classify
from flotilla.compose.model import Finding, Project
from flotilla.compose.paths import confined
from flotilla.models.filesystem import RESERVED_MOUNTS, overlaps


def scan(project: Project, *, env_dir: str | None = None, extra: Iterable[Finding] = ()) -> tuple[Finding, ...]:
    """`extra` and the project's own findings, and those about the task's files. With `env_dir`, check bind
    sources exist and stay inside it."""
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
