"""Temporary storage sandboxes: ordinary instances of the storage sandbox image that mount a directory of shared
storage, for the moments a process has to act on it directly."""

from __future__ import annotations

import logging
import posixpath
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from flotilla.core import volumes
from flotilla.core.labels import LAUNCH, ROLE, ROLE_STORAGE, TRIAL
from flotilla.core.reaper import Reaper
from flotilla.core.waiting import Expired, wait_running, within
from flotilla.platform.base import (
    Clock,
    ErrorCategory,
    ExternalPolicy,
    FlotillaError,
    InstanceSpec,
    Platform,
    Resources,
    SharedVolume,
    at_stage,
)
from flotilla.platform.sandbox_root import SandboxRoot

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class StorageSandboxSettings:
    """Image and limits of the temporary storage sandboxes (`[storage_sandbox]`)."""

    image: str  # small flotilla-provided image (repo@sha256:...) with mkdir, rm, ls, chown, chmod and tar
    # A sandbox mounts shared storage only; its resident command comes from the image. Tools the backend's per-exec
    # wrapper needs (OpenSandbox: `env -i`) must also be in the image at the unit path (`/.flotilla/bin/busybox`):
    # the wrapper path is deployment-wide config shared by all instances.
    entrypoint: tuple[str, ...] = ("/bin/sleep", "2147483647")
    mount_path: str = "/flotilla-root"  # mount point of the mounted directory inside the sandbox
    # 6Gi is the least a kata sandbox is opened with on the platform; at 512Mi one with a volume mounted never starts
    resources: Resources = field(default_factory=lambda: Resources(cpu="0.5", memory="6Gi"))
    ttl_s: int = 600  # platform TTL; a sandbox is deleted as soon as its caller is done with it
    start_timeout_s: float = 600.0  # create, then wait until running
    exec_timeout_s: float = 300.0  # per command

    def __post_init__(self) -> None:
        if self.ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        if not posixpath.isabs(self.mount_path):
            raise ValueError(f"mount_path must be absolute: {self.mount_path!r}")


def spec(launch_id: str, trial_id: str, settings: StorageSandboxSettings) -> InstanceSpec:
    """An ordinary instance of the storage sandbox image: no network, no unit or task label, the trial's directory
    mounted writable at the image's storage mount point."""
    return InstanceSpec(
        image=settings.image,
        entrypoint=settings.entrypoint,
        labels={LAUNCH: launch_id, TRIAL: trial_id, ROLE: ROLE_STORAGE},
        timeout_seconds=settings.ttl_s,
        resources=settings.resources,
        mounts=(
            SharedVolume(key=volumes.trial_key(launch_id, trial_id), mount_path=settings.mount_path, read_only=False),
        ),
        external=ExternalPolicy(mode="none"),
    )


@asynccontextmanager
async def storage_sandbox(
    platform: Platform, clock: Clock, reaper: Reaper, settings: StorageSandboxSettings, trial_id: str
) -> AsyncIterator[SandboxRoot]:
    """Yield the root of a storage sandbox of the trial, running; it is deleted on leaving, at the latest on
    release. A sandbox that cannot be created or started is an error for this trial only."""
    handle = await reaper.create_storage(trial_id, spec(reaper.launch_id, trial_id, settings))
    try:
        await wait_running(platform, clock, handle.iid, stage="prepare")
        yield SandboxRoot(platform, handle, settings.mount_path, clock=clock, label="storage sandbox")
    finally:
        reaper.discard(trial_id, handle.iid)


@asynccontextmanager
async def work_root(
    platform: Platform,
    clock: Clock,
    settings: StorageSandboxSettings,
    *,
    labels: Mapping[str, str] | None = None,
) -> AsyncIterator[SandboxRoot]:
    """Yield the work root as a running storage sandbox mounts it, for a process outside a run (`flotilla gc`,
    `flotilla probe`).

    The sandbox belongs to no launch: it carries the storage role label and no launch label, so no listing of a
    launch's units includes it. It is deleted on leaving; one that cannot be deleted expires by TTL.
    """
    try:
        handle = await platform.create(
            InstanceSpec(
                image=settings.image,
                entrypoint=settings.entrypoint,
                labels={ROLE: ROLE_STORAGE, **(labels or {})},
                timeout_seconds=settings.ttl_s,
                resources=settings.resources,
                mounts=(SharedVolume(key="", mount_path=settings.mount_path, read_only=False),),
                external=ExternalPolicy(mode="none"),
            )
        )
    except FlotillaError as exc:
        raise at_stage(exc, "prepare") from exc
    try:
        try:
            await within(clock, settings.start_timeout_s, wait_running(platform, clock, handle.iid, stage="prepare"))
        except Expired as exc:
            raise FlotillaError(
                f"storage sandbox {handle.iid} not ready within {settings.start_timeout_s}s",
                stage="prepare",
                category=ErrorCategory.CAPACITY,
                retryable=True,
            ) from exc
        yield SandboxRoot(
            platform,
            handle,
            settings.mount_path,
            clock=clock,
            label="storage sandbox",
            timeout_s=settings.exec_timeout_s,
        )
    finally:
        try:
            await platform.delete(handle.iid)
        except FlotillaError as exc:
            log.warning("Deleting storage sandbox %s failed, leaving it to the platform TTL: %s", handle.iid, exc)
