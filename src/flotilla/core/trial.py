"""Acquire, wire, and start one environment under an owned lifecycle."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from flotilla.core import hosts, labels, network, process, volumes
from flotilla.core.anchor import Anchor
from flotilla.core.reaper import Reaper
from flotilla.core.storage_sandbox import storage_sandbox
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
from flotilla.platform.sandbox_root import SandboxRoot, install_busybox

log = logging.getLogger(__name__)

ENTRYPOINT = ("tail", "-f", "/dev/null")  # placeholder entrypoint, the image's own `tail`
HOSTS_PATH = "/etc/hosts"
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
    address_timeout_s: float = 30.0
    wire_timeout_s: float = 60.0
    hosts_timeout_s: float = 30.0
    upload_timeout_s: float = 300.0
    prepare_timeout_s: float = 600.0
    start_slack_s: float = 120.0
    start_max_s: float = 1800.0
    process_poll_s: float = 2.0


@dataclass(frozen=True)
class Ready:
    """A ready trial: per-unit handles and internal addresses, main process IDs, stage durations (s), recreations."""

    handles: Mapping[str, InstanceHandle]
    addresses: Mapping[str, str]
    pids: Mapping[str, str]
    timings: Mapping[str, float]
    recreated: frozenset[str]


@dataclass(frozen=True)
class _VolumeWork:
    """What prepare does for one trial volume. Volumes that need nothing get none."""

    volume: TrialVolume
    writers: tuple[str, ...]  # units mounting it writable: ordinary ones first, plan order within each class
    owner: tuple[int, int] | None  # owner to give the directory; None leaves its ownership as it is
    open: bool  # whether its contents must be writable by every identity
    content: Path | None  # directory copied into it; None leaves the content as it is
    content_as: tuple[int, int]  # identity the content is written as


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
        anchor: Anchor,
        reaper: Reaper,
        plan: TrialPlan,
        trial_id: str,
        settings: TrialSettings,
    ) -> None:
        plan.validate()
        if settings.ttl_s <= 0:
            raise ValueError("ttl_s must be > 0")
        max_ttl = platform.caps.max_ttl_seconds
        self._ttl = min(settings.ttl_s, max_ttl) if max_ttl is not None else settings.ttl_s
        self._platform = platform
        self._clock = clock
        self._anchor = anchor
        self._reaper = reaper
        self._plan = plan
        self._trial_id = trial_id
        self._settings = settings
        self._handles: dict[str, InstanceHandle] = {}
        self._timings: dict[str, float] = {}
        self._recreated: set[str] = set()
        # Units that must be linked share one placement group; recreated units reuse it.
        self._grouped = network.link_members(plan) if network.topology(plan) is not None else frozenset()
        self._group = str(uuid.uuid4()) if self._grouped else None
        self._specs = {unit: self._spec(unit) for unit in sorted(plan.units)}

    @property
    def handles(self) -> Mapping[str, InstanceHandle]:
        """Units created so far (for failure diagnostics)."""
        return dict(self._handles)

    async def start(self) -> Ready:
        s = self._settings
        await self._stage("create", s.create_timeout_s, self._create_all)
        work = self._volume_work()
        if work:
            await self._stage("prepare", s.prepare_timeout_s, lambda: run_all(self._prepare_volume(w) for w in work))
        # A single-unit trial has no peer to look up: skip the address round-trip and the hosts
        # write, so a backend with no internal address per sandbox runs it (RL's whole shape).
        # `extra_hosts` are literal addresses, written without any platform lookup.
        interconnect = len(self._plan.units) > 1
        addresses = await self._stage("address", s.address_timeout_s, self._addresses) if interconnect else {}
        topo = network.topology(self._plan)
        if topo is not None:
            members = {u: self._handles[u] for u in network.link_members(self._plan)}
            await self._stage("wire", s.wire_timeout_s, lambda: self._platform.link(members, topo))
        if interconnect or any(u.extra_hosts for u in self._plan.units.values()):
            await self._stage("hosts", s.hosts_timeout_s, lambda: self._write_hosts(addresses))
        if any(u.uploads for u in self._plan.units.values()):
            await self._stage("upload", s.upload_timeout_s, self._upload)
        start_timeout = process.start_timeout(self._plan, slack_s=s.start_slack_s, cap_s=s.start_max_s)
        started = await self._stage(
            "start",
            start_timeout,
            lambda: process.start_all(
                self._platform, self._clock, self._plan, self._handles, poll_interval_s=s.process_poll_s
            ),
        )
        return Ready(
            handles=dict(self._handles),
            addresses=addresses,
            pids=started.pids,
            timings=dict(self._timings),
            recreated=frozenset(self._recreated),
        )

    @property
    def timings(self) -> dict[str, float]:
        """Completed stage durations, including failed stages."""
        return dict(self._timings)

    async def _stage[T](self, stage: Stage, timeout: float, run: Callable[[], Awaitable[T]]) -> T:
        """Run under the `stage` timeout; timeouts raise `transient` for the stage, platform errors move onto it."""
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

    def _volume_work(self) -> list[_VolumeWork]:
        """Per trial volume, in plan order: who writes it, the owner its directory is given, whether its contents
        are opened to every identity, and the content to copy into it.

        The directory keeps its ownership when every writer's create declared it, all writers share one identity
        and none runs privileged. Otherwise the first writer (plan order) owns it, and the contents are opened
        when the writers' identities differ or one of them runs privileged: privileged root is not the owner.
        Content is written as the first writer's identity, or as root when no unit mounts the volume writable.
        """
        units = self._plan.units
        work: list[_VolumeWork] = []
        for vol in self._plan.volumes:
            writers = [u for u, spec in units.items() if any(m.key == vol.key and not m.read_only for m in spec.mounts)]
            first = units[writers[0]].context if writers else None
            identities = {(units[u].context.uid, units[u].context.gid) for u in writers}
            privileged = any(units[u].privileged_runtime for u in writers)
            declared = all(self._handles[u].mount_ownership_declared for u in writers)
            owner: tuple[int, int] | None = None
            if writers and not (declared and len(identities) == 1 and not privileged):
                owner = (first.uid, first.gid) if first else None
            content = None if vol.copy_from is None else self._plan.task_dir / vol.copy_from
            opened = owner is not None and (len(identities) > 1 or privileged)
            if owner is not None or opened or content is not None:
                work.append(
                    _VolumeWork(
                        volume=vol,
                        writers=tuple(sorted(writers, key=lambda u: units[u].privileged_runtime)),
                        owner=owner,
                        open=opened,
                        content=content,
                        content_as=(first.uid, first.gid) if first else (0, 0),
                    )
                )
        return work

    async def _prepare_volume(self, work: _VolumeWork) -> None:
        """Arrange one volume through a single sandbox: ownership, then content, then permissions.

        The sandbox is the first writer whose root can change the owner, ordinary units before privileged ones;
        a storage sandbox when none can, or when no unit mounts the volume writable. A unit whose root cannot
        is passed over; that none can is not an error while the storage sandbox works.
        """
        if work.owner is None and work.writers:
            root, key = self._writer_root(work.writers[0], work.volume)
            await self._populate(root, key, work)
            return
        if work.owner is not None:
            for unit in work.writers:
                root, key = self._writer_root(unit, work.volume)
                try:
                    await root.chown(key, *work.owner, stage="prepare")
                except FlotillaError as exc:
                    log.info(
                        "trial %s: unit %s cannot take ownership of volume %s; trying the next sandbox: %s",
                        self._trial_id,
                        unit,
                        work.volume.key,
                        exc,
                    )
                    continue
                await self._populate(root, key, work)
                return
        async with storage_sandbox(
            self._platform, self._clock, self._reaper, self._anchor.settings, self._trial_id
        ) as root:
            if work.owner is not None:
                await root.chown(work.volume.key, *work.owner, stage="prepare")
            await self._populate(root, work.volume.key, work)

    def _writer_root(self, unit: str, volume: TrialVolume) -> tuple[SandboxRoot, str]:
        """The root at `/` of the unit and the key of its writable mount of `volume`."""
        mount = next(m for m in self._plan.units[unit].mounts if m.key == volume.key and not m.read_only)
        root = SandboxRoot(
            self._platform, self._handles[unit], "/", clock=self._clock, label=f"unit {unit}", busybox=True
        )
        return root, mount.target.lstrip("/")

    async def _populate(self, root: SandboxRoot, key: str, work: _VolumeWork) -> None:
        """Copy the volume's content through `root`, then make the volume writable by every identity where that
        is needed. A source the client cannot copy is the task's error; the platform's own errors keep theirs."""
        if work.content is not None:
            try:
                await root.put_tree(work.content, key, uid=work.content_as[0], gid=work.content_as[1], stage="prepare")
            except ValueError as exc:
                raise FlotillaError(
                    f"volume {work.volume.key} content cannot be copied: {exc}",
                    stage="prepare",
                    category=ErrorCategory.INVALID,
                    retryable=False,
                ) from exc
        if work.open:
            await root.open_permissions(key, stage="prepare")

    async def _upload(self) -> None:
        """Copy each unit's uploads into its sandbox, as that unit's own identity, all units at once."""
        await run_all(self._upload_unit(unit) for unit in sorted(self._plan.units))

    async def _upload_unit(self, unit: str) -> None:
        spec = self._plan.units[unit]
        if not spec.uploads:
            return
        unit_root = SandboxRoot(self._platform, self._handles[unit], "/", clock=self._clock)
        # Within a unit the plan's order holds: an outer target is uploaded before a nested one.
        for upload in spec.uploads:
            source = None if upload.source is None else self._plan.task_dir / upload.source
            await unit_root.put_tree(
                source,
                upload.target.lstrip("/"),
                uid=spec.context.uid,
                gid=spec.context.gid,
                stage="upload",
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
                # No recreation once the launch is deactivated (lost), nor for failures a new instance cannot fix.
                if wait_s is None or not exc.retryable or exc.category is ErrorCategory.LOST:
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
        """Create the unit, wait until it runs, and write BusyBox into it: the image does not ship one, and every
        command the unit runs goes through it."""
        handle = await self._reaper.create(self._trial_id, unit, self._specs[unit])
        self._handles[unit] = handle
        await wait_running(
            self._platform, self._clock, handle.iid, stage="create", pending_limit_s=self._settings.pending_timeout_s
        )
        await install_busybox(self._platform, handle)

    def _spec(self, unit: str) -> InstanceSpec:
        u = self._plan.units[unit]
        return InstanceSpec(
            image=u.image,
            entrypoint=ENTRYPOINT,
            labels=self._labels(unit),
            timeout_seconds=self._ttl,
            resources=u.resources,
            volumes=volumes.unit_volumes(self._plan, unit, launch_id=self._anchor.launch_id, trial_id=self._trial_id),
            external=network.external_policy(self._plan, unit, self._settings.external),
            privileged=u.privileged_runtime,
            devices=u.devices,
            readonly_rootfs=u.readonly_rootfs,
            tmpfs_mounts=(*u.tmpfs_mounts, *volumes.framework_tmpfs(u)),
            shm_size_bytes=u.shm_size_bytes,
            group=self._group if unit in self._grouped else None,
        )

    def _labels(self, unit: str) -> dict[str, str]:
        """Instance labels; values used for listing are validated verbatim, the task label is sanitized."""
        limit = self._platform.caps.max_label_value_len
        return {
            labels.LAUNCH: labels.require_value(labels.LAUNCH, self._anchor.launch_id, limit),
            labels.TRIAL: labels.require_value(labels.TRIAL, self._trial_id, limit),
            labels.UNIT: labels.require_value(labels.UNIT, unit, limit),
            labels.TASK: labels.sanitize_value(self._plan.task, limit),
            labels.ROLE: labels.ROLE_UNIT,
        }

    async def _addresses(self) -> dict[str, str]:
        names = sorted(self._plan.units)
        found = await run_all(self._platform.internal_address(self._handles[u]) for u in names)
        return dict(zip(names, found, strict=True))

    async def _write_hosts(self, addresses: Mapping[str, str]) -> None:
        await run_all(self._write_unit_hosts(u, addresses) for u in sorted(self._plan.units))

    async def _write_unit_hosts(self, unit: str, addresses: Mapping[str, str]) -> None:
        """Read the original hosts, replace the marked block, write, and verify by reading back."""
        handle = self._handles[unit]
        original = (await self._platform.read_file(handle, HOSTS_PATH)).decode()
        content = hosts.merge(original, hosts.block(hosts.entries(self._plan, unit, addresses))).encode()
        await self._platform.write_file(handle, HOSTS_PATH, content, mode=0o644, uid=0, gid=0)
        if await self._platform.read_file(handle, HOSTS_PATH) != content:
            raise FlotillaError(
                f"{unit}: /etc/hosts read-back differs from what was written (the platform may rewrite it at runtime)",
                stage="hosts",
                category=ErrorCategory.INVALID,
                retryable=False,
                service=unit,
            )
