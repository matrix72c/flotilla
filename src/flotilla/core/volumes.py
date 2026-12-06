"""Confine mounts to launch-owned directories, and the framework's own tmpfs."""

from __future__ import annotations

import posixpath
from dataclasses import replace

from flotilla.models.plan import TrialPlan, Unit
from flotilla.platform.base import SharedVolume, TmpfsMount

LAUNCHES = "launches"

#: The framework's own directory in a unit: BusyBox lives under it.
FRAMEWORK_DIR = "/.flotilla"
#: Room above the largest transfer archive in the `FRAMEWORK_DIR` tmpfs of a read-only root.
_FRAMEWORK_HEADROOM = 32 * 1024 * 1024
#: The tmpfs size when the deployment states no transfer limit.
_FRAMEWORK_DEFAULT = 512 * 1024 * 1024


def launch_key(launch_id: str) -> str:
    return f"{LAUNCHES}/{launch_id}"


def trial_key(launch_id: str, trial_id: str) -> str:
    return f"{LAUNCHES}/{launch_id}/{trial_id}"


def framework_tmpfs(unit: Unit, max_transfer_bytes: int | None) -> tuple[TmpfsMount, ...]:
    """The framework's own tmpfs mounts of a unit: a read-only root cannot take BusyBox or transfer archives, so such
    a unit gets `FRAMEWORK_DIR` as a tmpfs sized for the largest transfer plus headroom; sticky and world-writable
    like /tmp, so any service identity can stage."""
    if not unit.readonly_rootfs:
        return ()
    size = (max_transfer_bytes or _FRAMEWORK_DEFAULT) + _FRAMEWORK_HEADROOM
    return (TmpfsMount(FRAMEWORK_DIR, size),)


def scratch_dir(unit: Unit, default: str) -> str:
    """Where transfer archives are staged in the unit."""
    return FRAMEWORK_DIR if unit.readonly_rootfs else default


def writers(plan: TrialPlan, key: str) -> frozenset[tuple[int, int]]:
    """The identities of every unit mounting trial volume `key` writable."""
    return frozenset(
        (unit.context.uid, unit.context.gid)
        for unit in plan.units.values()
        if any(m.key == key and not m.read_only for m in unit.mounts)
    )


def resolve(key: str, launch_id: str, trial_id: str) -> str:
    """A trial volume's key relative to the work storage root."""
    parts = key.split("/") if key else []
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"invalid volume key: {key!r}")
    return posixpath.join(trial_key(launch_id, trial_id), *parts)


def unit_volumes(plan: TrialPlan, unit: str, *, launch_id: str, trial_id: str) -> tuple[SharedVolume, ...]:
    """All shared volumes of a unit, in manifest order (outer nested mounts first): the trial volumes, keyed
    relative to the work storage root, each writable one with every identity that writes it; then the caller's."""
    own = tuple(
        replace(
            m,
            key=resolve(m.key, launch_id, trial_id),
            writers=frozenset() if m.read_only else writers(plan, m.key),
        )
        for m in plan.units[unit].mounts
    )
    return (*own, *plan.external_mounts.get(unit, ()))
