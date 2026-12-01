"""A trial's temporary storage sandbox: an ordinary instance, mounted on the trial's directory, that arranges a
volume's ownership when no unit can."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from flotilla.core import labels, volumes
from flotilla.core.anchor import AnchorSettings
from flotilla.core.reaper import Reaper
from flotilla.core.waiting import wait_running
from flotilla.platform.base import Clock, ExternalPolicy, InstanceSpec, Platform, SharedVolume
from flotilla.platform.sandbox_root import SandboxRoot


def spec(launch_id: str, trial_id: str, settings: AnchorSettings) -> InstanceSpec:
    """An ordinary instance of the management image: no network, no unit or task label, the trial's directory
    mounted writable where the anchor mounts the work root."""
    return InstanceSpec(
        image=settings.image,
        entrypoint=settings.entrypoint,
        labels={labels.LAUNCH: launch_id, labels.TRIAL: trial_id, labels.ROLE: labels.ROLE_STORAGE},
        timeout_seconds=settings.ttl_s,
        resources=settings.resources,
        volumes=(
            SharedVolume(key=volumes.trial_key(launch_id, trial_id), mount_path=settings.mount_path, read_only=False),
        ),
        external=ExternalPolicy(mode="none"),
    )


@asynccontextmanager
async def storage_sandbox(
    platform: Platform, clock: Clock, reaper: Reaper, settings: AnchorSettings, trial_id: str
) -> AsyncIterator[SandboxRoot]:
    """Yield the root of a storage sandbox of the trial, running; it is deleted on leaving, at the latest on
    release. A sandbox that cannot be created or started is an error for this trial only."""
    handle = await reaper.create_storage(trial_id, spec(reaper.launch_id, trial_id, settings))
    try:
        await wait_running(platform, clock, handle.iid, stage="prepare")
        yield SandboxRoot(platform, handle, settings.mount_path, clock=clock, label="storage sandbox")
    finally:
        reaper.discard(trial_id, handle.iid)
