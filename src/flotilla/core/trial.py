"""Acquire, wire, and start one environment under an owned lifecycle."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from flotilla.core import labels, network, process, volumes
from flotilla.core.reaper import Reaper
from flotilla.core.waiting import Expired, run_all, wait_running, within
from flotilla.models.plan import TrialPlan, TrialVolume
from flotilla.platform.base import (
    Clock,
    ErrorCategory,
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    InstanceSpec,
    Platform,
    Stage,
    at_stage,
)
from flotilla.storage import Storage

log = logging.getLogger(__name__)

# Waits before each recreation of a unit whose create failed. Platform trouble comes in windows of minutes, and a
# retry that waits for nothing lands in the same one.
RECREATE_DELAYS_S = (30.0, 60.0, 120.0, 240.0)


@dataclass(frozen=True)
class TrialSettings:
    """`[timeouts]` and the deployment parameters used by a trial."""

    external: ExternalPolicy  # caller egress policy `[network] external`
    ttl_s: int = 6 * 3600  # platform TTL per instance; capped at the deployment max_ttl_seconds
    create_timeout_s: float = 600.0
    pending_timeout_s: float | None = None  # per instance: replace one still pending after this long
    connect_timeout_s: float = 120.0
    upload_timeout_s: float = 300.0
    prepare_timeout_s: float = 600.0
    start_slack_s: float = 120.0
    start_max_s: float = 1800.0
    process_poll_s: float = 2.0


@dataclass(frozen=True)
class Ready:
    """A ready trial: per-unit handles, stage durations (s), recreations."""

    handles: Mapping[str, InstanceHandle]
    timings: Mapping[str, float]
    recreated: frozenset[str]


class Trial:
    """Startup of one trial. The caller has called `reaper.track(trial_id)`; afterwards (success, failure, or
    cancellation) it must call `reaper.release`.

    The constructor validates the plan and computes every unit's `InstanceSpec`: label, egress, and volume key errors
    raise `ValueError` before any platform call (a manifest or translation bug, not a platform issue).
    """

    def __init__(
        self,
        platform: Platform,
        clock: Clock,
        launch_id: str,
        reaper: Reaper,
        plan: TrialPlan,
        trial_id: str,
        settings: TrialSettings,
        *,
        storage: Storage,
    ) -> None:
        plan.validate()
        if settings.ttl_s <= 0:
            raise ValueError("ttl_s must be > 0")
        max_ttl = platform.caps.max_ttl_seconds
        self._ttl = min(settings.ttl_s, max_ttl) if max_ttl is not None else settings.ttl_s
        self._platform = platform
        self._clock = clock
        self._launch_id = launch_id
        self._reaper = reaper
        self._plan = plan
        self._trial_id = trial_id
        self._settings = settings
        self._storage = storage  # the work storage, where trial volumes live
        self._handles: dict[str, InstanceHandle] = {}
        self._timings: dict[str, float] = {}
        self._recreated: set[str] = set()
        # Units that must be linked share one placement group; recreated units reuse it.
        self._topology = network.topology(plan)
        self._grouped = self._topology.members() if self._topology.linked() else frozenset()
        self._group = str(uuid.uuid4()) if self._grouped else None
        self._specs = {unit: self._spec(unit) for unit in sorted(plan.units)}

    @property
    def handles(self) -> Mapping[str, InstanceHandle]:
        """Units created so far (for failure diagnostics)."""
        return dict(self._handles)

    async def start(self) -> Ready:
        s = self._settings
        seeded = [volume for volume in self._plan.volumes if volume.copy_from is not None]
        if seeded:
            await self._stage("prepare", s.prepare_timeout_s, lambda: run_all(self._seed(v) for v in seeded))
        await self._stage("create", s.create_timeout_s, self._create_all)
        members = dict(self._handles)
        await self._stage("connect", s.connect_timeout_s, lambda: self._platform.connect(members, self._topology))
        if any(u.uploads for u in self._plan.units.values()):
            await self._stage("upload", s.upload_timeout_s, self._upload)
        start_timeout = process.start_timeout(self._plan, slack_s=s.start_slack_s, cap_s=s.start_max_s)
        await self._stage(
            "start",
            start_timeout,
            lambda: process.start_all(
                self._platform, self._clock, self._plan, self._handles, poll_interval_s=s.process_poll_s
            ),
        )
        return Ready(
            handles=dict(self._handles),
            timings=dict(self._timings),
            recreated=frozenset(self._recreated),
        )

    @property
    def timings(self) -> dict[str, float]:
        """Completed stage durations, including failed stages."""
        return dict(self._timings)

    async def _stage[T](self, stage: Stage, timeout: float, run: Callable[[], Awaitable[T]]) -> T:
        """Run under the `stage` timeout; a timeout raises `transient` for the stage, and an error that carries
        no stage yet is attributed to it."""
        began = self._clock.monotonic()
        try:
            return await within(self._clock, timeout, run())
        except Expired as exc:
            raise FlotillaError(
                f"{stage} stage exceeded {timeout}s",
                stage=stage,
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            ) from exc
        except FlotillaError as exc:
            raise at_stage(exc, stage) from exc
        finally:
            self._timings[stage] = self._clock.monotonic() - began

    async def _seed(self, volume: TrialVolume) -> None:
        """Copy a volume's content from the task directory into the work storage, before any instance mounts it.

        The content is written as the volume's one writer when it has one, else as root; making it writable by
        every writer is the backend's. A source the client cannot copy is the task's error; the storage's own
        errors keep theirs.
        """
        assert volume.copy_from is not None
        owners = volumes.writers(self._plan, volume.key)
        uid, gid = next(iter(owners)) if len(owners) == 1 else (0, 0)
        key = volumes.resolve(volume.key, self._launch_id, self._trial_id)
        try:
            await self._storage.files.put_tree(self._plan.task_dir / volume.copy_from, key, uid=uid, gid=gid)
        except ValueError as exc:
            raise FlotillaError(
                f"volume {volume.key} content cannot be copied: {exc}",
                stage="prepare",
                category=ErrorCategory.INVALID,
                retryable=False,
            ) from exc

    async def _upload(self) -> None:
        """Copy each unit's uploads into its sandbox, as that unit's own identity, all units at once."""
        await run_all(self._upload_unit(unit) for unit in sorted(self._plan.units))

    async def _upload_unit(self, unit: str) -> None:
        spec = self._plan.units[unit]
        if not spec.uploads:
            return
        unit_root = self._platform.files(self._handles[unit])
        # Within a unit the plan's order holds: an outer target is uploaded before a nested one.
        for upload in spec.uploads:
            source = None if upload.source is None else self._plan.task_dir / upload.source
            await unit_root.put_tree(
                source,
                upload.target.lstrip("/"),
                uid=spec.context.uid,
                gid=spec.context.gid,
            )

    async def _create_all(self) -> None:
        await run_all(self._create_unit(u) for u in sorted(self._plan.units))

    async def _create_unit(self, unit: str) -> None:
        delays = iter(RECREATE_DELAYS_S)
        while True:
            try:
                await self._create_once(unit)
                return
            except FlotillaError as exc:
                wait_s = next(delays, None)
                # No recreation for failures a new instance cannot fix.
                if wait_s is None or not exc.retryable:
                    raise
                log.warning(
                    "trial %s unit %s create failed, deleting and recreating in %.0fs: %s",
                    self._trial_id,
                    unit,
                    wait_s,
                    exc,
                )
                old = self._handles.pop(unit, None)
                if old is not None:
                    self._reaper.discard(self._trial_id, old.iid)
                self._recreated.add(unit)
                await self._clock.sleep(wait_s)

    async def _create_once(self, unit: str) -> None:
        """Create the unit and wait until it runs; its main process starts later (`process.start_all`)."""
        handle = await self._reaper.create(self._trial_id, unit, self._specs[unit])
        self._handles[unit] = handle
        await wait_running(
            self._platform, self._clock, handle.iid, stage="create", pending_limit_s=self._settings.pending_timeout_s
        )

    def _spec(self, unit: str) -> InstanceSpec:
        u = self._plan.units[unit]
        return InstanceSpec(
            image=u.image,
            hostname=u.hostname,
            tty=u.tty,
            stdin_open=u.stdin_open,
            memswap_limit=u.memswap_limit,
            main=process.main_process(u),
            labels=self._labels(unit),
            timeout_seconds=self._ttl,
            resources=u.resources,
            requirements=u.requirements,
            mounts=volumes.unit_volumes(self._plan, unit, launch_id=self._launch_id, trial_id=self._trial_id),
            external=network.egress(self._plan, unit, network.NONE if self._plan.offline else self._settings.external),
            privileged=u.privileged,
            devices=u.devices,
            security=u.security,
            readonly_rootfs=u.readonly_rootfs,
            tmpfs_mounts=(*u.tmpfs_mounts, *volumes.framework_tmpfs(u, self._platform.caps.max_transfer_bytes)),
            shm_size_bytes=u.shm_size_bytes,
            group=self._group if unit in self._grouped else None,
        )

    def _labels(self, unit: str) -> dict[str, str]:
        """Instance labels; values used for listing are validated verbatim, the task label is sanitized."""
        limit = self._platform.caps.max_label_value_len
        return {
            labels.LAUNCH: labels.require_value(labels.LAUNCH, self._launch_id, limit),
            labels.TRIAL: labels.require_value(labels.TRIAL, self._trial_id, limit),
            labels.UNIT: labels.require_value(labels.UNIT, unit, limit),
            labels.TASK: labels.sanitize_value(self._plan.task, limit),
            labels.ROLE: labels.ROLE_UNIT,
        }
