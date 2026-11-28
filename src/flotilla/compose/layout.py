"""Decide what a unit mounts from shared storage and what the client uploads into it.

A bind source only one reference names -- read-only or that one unit's own writable copy --
needs no shared storage: the client uploads the file or directory into the sandbox before it
starts. So does a read-only source any number of references name: the same bytes per sandbox,
with no live sharing to preserve; a source that is a single file is the same, however many
references it has, because a trial volume is a directory and cannot back a file. What is left
-- a bind group or a named volume that several references share, at least one writing, or any
reference on a read-only-root service, whose root filesystem cannot receive an upload -- is
this trial's own storage, created and populated under its own directory.
"""

from __future__ import annotations

import posixpath
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from flotilla.compose.model import Service


@dataclass(frozen=True)
class MountPlan:
    """One real mount; the current attempt owns its backing storage under the trial directory."""

    key: str
    target: str
    read_only: bool


@dataclass(frozen=True)
class UploadPlan:
    """One file or directory the client copies into the sandbox: a bind source it alone
    references, or an empty directory where a named volume would otherwise sit.

    `source` is relative to the environment directory; `None` means an empty directory.
    """

    source: str | None
    target: str


@dataclass(frozen=True)
class VolumePlan:
    """A named volume and the (unit, target, read_only) references that mount it."""

    name: str
    references: tuple[tuple[str, str, bool], ...]


@dataclass(frozen=True)
class BindGroup:
    """Equal sources and ancestor/subpath sources retain one backing object.

    `mode="task"` means every reference is read-only, so each sandbox gets its own uploaded copy;
    `mode="trial"` means something writes it. `shared` is when the group is trial-owned storage
    instead of per-sandbox uploads: several references with a writer, or any reference belonging
    to a service with a read-only root filesystem, which cannot receive an upload. A group whose
    root is a single file is never shared: a trial volume is a directory and cannot back a file.
    """

    index: int
    root: str
    mode: Literal["task", "trial"]
    shared: bool
    references: tuple[tuple[str, str, str, bool], ...]


@dataclass(frozen=True)
class Layout:
    volumes: tuple[VolumePlan, ...]
    binds: tuple[BindGroup, ...]
    mounts: Mapping[str, tuple[MountPlan, ...]]
    uploads: Mapping[str, tuple[UploadPlan, ...]]


def classify(services: Mapping[str, Service], is_file: Callable[[str], bool] | None = None) -> Layout:
    """Split references between per-sandbox uploads and trial-owned storage.

    Classification is offline: whether a bind source names a file rather than a directory is a
    property of the task directory, so the caller that has one passes `is_file` and every
    reference to that source becomes an upload.
    """
    file_test = is_file or (lambda source: False)
    locked = {name for name, svc in services.items() if svc.readonly_rootfs}
    vol_refs: dict[str, list[tuple[str, str, bool]]] = {}
    bind_refs: list[tuple[str, str, str, bool]] = []
    order: list[tuple[str, str]] = []
    for name, service in services.items():
        for mount in service.volumes:
            if mount.kind == "volume":
                vol_refs.setdefault(mount.source, []).append((name, mount.target, mount.read_only))
            else:
                bind_refs.append((name, posixpath.normpath(mount.source), mount.target, mount.read_only))
            order.append((name, mount.target))

    uploads: dict[tuple[str, str], UploadPlan] = {}
    volumes = tuple(
        VolumePlan(name, tuple(refs))
        for name, refs in sorted(vol_refs.items())
        if len(refs) > 1 or refs[0][0] in locked
    )
    for refs in sorted(vol_refs.values()):
        if len(refs) == 1 and refs[0][0] not in locked:
            unit, target, _ = refs[0]
            uploads[(unit, target)] = UploadPlan(None, target)
    sources = sorted({src for _, src, _, _ in bind_refs}, key=lambda s: (s.count("/"), s))
    roots: list[str] = []
    for source in sources:
        if not any(_within(source, root) for root in roots):
            roots.append(source)
    binds = []
    for index, root in enumerate(sorted(roots)):
        references = tuple(ref for ref in bind_refs if _within(ref[1], root))
        # One writable reference makes the whole group the trial's, because they share storage.
        mode: Literal["task", "trial"] = "task" if all(ref[3] for ref in references) else "trial"
        shared = not file_test(root) and (
            (mode == "trial" and len(references) > 1) or any(ref[0] in locked for ref in references)
        )
        binds.append(BindGroup(index, root, mode, shared, references))
    by_target: dict[tuple[str, str], MountPlan] = {}
    for volume in volumes:
        for unit, target, read_only in volume.references:
            by_target[(unit, target)] = MountPlan(volume.name, target, read_only)
    for group in binds:
        for unit, source, target, read_only in group.references:
            if not group.shared:
                uploads[(unit, target)] = UploadPlan(source.removeprefix("./"), target)
                continue
            subpath = posixpath.relpath(source, group.root)
            key = f"binds/{group.index}" + (f"/{subpath}" if subpath != "." else "")
            by_target[(unit, target)] = MountPlan(key, target, read_only)
    mounts: dict[str, list[MountPlan]] = {}
    uploads_by_unit: dict[str, list[UploadPlan]] = {}
    for unit, target in sorted(order, key=lambda item: item[1].count("/")):
        if (unit, target) in by_target:
            mounts.setdefault(unit, []).append(by_target[(unit, target)])
        else:
            uploads_by_unit.setdefault(unit, []).append(uploads[(unit, target)])
    return Layout(
        volumes,
        tuple(binds),
        {unit: tuple(items) for unit, items in mounts.items()},
        {unit: tuple(items) for unit, items in uploads_by_unit.items()},
    )


def _within(path: str, root: str) -> bool:
    return root == "." or path == root or path.startswith(root + "/")
