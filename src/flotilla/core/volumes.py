"""Confine mounts to launch-owned directories, and the framework's own tmpfs."""

from __future__ import annotations

import posixpath
from dataclasses import replace

from flotilla.models.plan import TrialPlan, Unit
from flotilla.platform.base import SharedVolume, TmpfsMount
from flotilla.platform.toolkit import TRANSFER_LIMIT_BYTES

LAUNCHES = "launches"

#: The framework's own directory in a unit: BusyBox lives under it.
FRAMEWORK_DIR = "/.flotilla"
#: A read-only root cannot take BusyBox or transfer archives, so such a unit gets `FRAMEWORK_DIR` as a tmpfs sized
#: for the largest transfer plus headroom; sticky and world-writable like /tmp, so any service identity can stage.
FRAMEWORK_TMPFS = TmpfsMount(FRAMEWORK_DIR, TRANSFER_LIMIT_BYTES + 32 * 1024 * 1024)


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
    """All shared volumes of a unit, in manifest order (outer nested mounts first): the trial volumes, keyed
    relative to the shared root and owned by the unit's identity where it writes them, then the caller's."""
    ctx = plan.units[unit].context
    own = tuple(
        replace(m, key=_resolve(m.key, launch_id, trial_id), owner=None if m.read_only else (ctx.uid, ctx.gid))
        for m in plan.units[unit].mounts
    )
    return (*own, *plan.external_mounts.get(unit, ()))


def _resolve(key: str, launch_id: str, trial_id: str) -> str:
    parts = key.split("/") if key else []
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"invalid volume key: {key!r}")
    return posixpath.join(trial_key(launch_id, trial_id), *parts)
