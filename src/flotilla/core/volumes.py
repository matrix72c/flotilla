"""Confine mounts to launch-owned directories, and the framework's own tmpfs."""

from __future__ import annotations

import posixpath

from flotilla.models.plan import TrialPlan, Unit
from flotilla.platform.base import SharedVolume, TmpfsMount
from flotilla.platform.fileroot import MAX_TRANSFER_BYTES

LAUNCHES = "launches"

#: The framework's own directory in a unit: BusyBox lives under it.
FRAMEWORK_DIR = "/.flotilla"
#: A read-only root cannot take BusyBox or transfer archives, so such a unit gets `FRAMEWORK_DIR` as a tmpfs sized
#: for the largest transfer plus headroom; sticky and world-writable like /tmp, so any service identity can stage.
FRAMEWORK_TMPFS = TmpfsMount(FRAMEWORK_DIR, MAX_TRANSFER_BYTES + 32 * 1024 * 1024)


def launch_key(launch_id: str) -> str:
    return f"{LAUNCHES}/{launch_id}"


def trial_key(launch_id: str, trial_id: str) -> str:
    return f"{LAUNCHES}/{launch_id}/{trial_id}"


def framework_tmpfs(unit: Unit) -> tuple[TmpfsMount, ...]:
    """The framework's own tmpfs mounts of a unit."""
    return (FRAMEWORK_TMPFS,) if unit.readonly_rootfs else ()


def scratch_dir(unit: Unit, default: str) -> str:
    """Where transfer archives are staged in the unit."""
    return FRAMEWORK_DIR if unit.readonly_rootfs else default


def unit_volumes(plan: TrialPlan, unit: str, *, launch_id: str, trial_id: str) -> tuple[SharedVolume, ...]:
    """All shared volumes of a unit, in manifest order (outer nested mounts first)."""
    out: list[SharedVolume] = []
    ctx = plan.units[unit].context
    for m in plan.units[unit].mounts:
        owner = None if m.read_only else (ctx.uid, ctx.gid)
        out.append(
            SharedVolume(
                key=_resolve(m.key, launch_id, trial_id), mount_path=m.target, read_only=m.read_only, owner=owner
            )
        )
    out.extend(plan.external_mounts.get(unit, ()))
    return tuple(out)


def _resolve(key: str, launch_id: str, trial_id: str) -> str:
    parts = key.split("/") if key else []
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"invalid volume key: {key!r}")
    return posixpath.join(trial_key(launch_id, trial_id), *parts)
