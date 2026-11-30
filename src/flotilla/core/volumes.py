"""Confine mounts to launch-owned directories."""

from __future__ import annotations

import posixpath

from flotilla.models.plan import TrialPlan
from flotilla.platform.base import SharedVolume

LAUNCHES = "launches"
SHARE = "share"
SHARE_MOUNT = "/.flotilla"

#: Top-level storage keys that are flotilla's own state, not anyone's task data.
RESERVED_KEYS = frozenset({LAUNCHES, SHARE})


def launch_key(launch_id: str) -> str:
    return f"{LAUNCHES}/{launch_id}"


def trial_key(launch_id: str, trial_id: str) -> str:
    return f"{LAUNCHES}/{launch_id}/{trial_id}"


def share_key(release: str) -> str:
    return f"{SHARE}/releases/{release}"


def unit_volumes(
    plan: TrialPlan,
    unit: str,
    *,
    share_release: str,
    launch_id: str,
    trial_id: str,
) -> tuple[SharedVolume, ...]:
    """All shared volumes of a unit: share first, then manifest order (outer nested mounts first)."""
    out = [SharedVolume(key=share_key(share_release), mount_path=SHARE_MOUNT, read_only=True)]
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
