"""Acquire, wire, and start one environment under an owned lifecycle."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace

from flotilla._io import owned_io
from flotilla.core import hosts, labels, network, process, volumes
from flotilla.core.anchor import Anchor
from flotilla.core.reaper import Reaper
from flotilla.core.waiting import Expired, run_all, wait_running, within
from flotilla.models.plan import TrialPlan, TrialVolume
from flotilla.platform.base import (
    RUNTIME_MOUNT,
    Clock,
    ErrorCategory,
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    InstanceSpec,
    Platform,
    SharedVolume,
    Stage,
    at_stage,
)
from flotilla.platform.fileroot import pack_dir
from flotilla.platform.sandbox_root import SandboxRoot

log = logging.getLogger(__name__)

ENTRYPOINT = (process.BUSYBOX, "sleep", "2147483647")  # placeholder entrypoint
HOSTS_PATH = "/etc/hosts"
# Waits before each recreation of a unit whose create failed. Platform trouble comes in windows of minutes, and a
# retry that waits for nothing lands in the same one.
RECREATE_DELAYS_S = (30.0, 60.0, 120.0, 240.0)


@dataclass(frozen=True)
class TrialSettings:
    """`[timeouts]` and the deployment parameters used by a trial."""

    share_release: str  # pinned share release
    external: ExternalPolicy  # caller egress policy `[network] external`
    ttl_s: int = 6 * 3600  # platform TTL per instance; capped at the deployment max_ttl_seconds
    create_timeout_s: float = 600.0
    pending_timeout_s: float | None = None  # per instance: replace one still pending after this long
    address_timeout_s: float = 30.0
    wire_timeout_s: float = 60.0
    hosts_timeout_s: float = 30.0
    upload_timeout_s: float = 300.0
    scratch_dir: str = "/tmp"  # in-sandbox transfer scratch; a read-only root uses the runtime mount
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
        if self._plan.volumes or any(u.readonly_rootfs for u in self._plan.units.values()):
            await self._stage("prepare", s.prepare_timeout_s, self._prepare)
        await self._stage("create", s.create_timeout_s, self._create_all)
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

    async def _prepare(self) -> None:
        """Prepare this trial's shared volume dirs via the anchor. Dirs are registered before creation so partial ones
        are reaped."""
        base = volumes.trial_key(self._anchor.launch_id, self._trial_id)
        self._reaper.add_dir(self._trial_id, base)
        await self._anchor.root.mkdir(base, stage="prepare")
        await run_all(self._prepare_volume(f"{base}/{vol.key}", vol) for vol in self._plan.volumes)
        # Privileged-runtime root cannot write anchor-owned content; open what such units mount writable.
        writable = {
            f"{base}/{m.key}"
            for u in self._plan.units.values()
            if u.privileged_runtime
            for m in u.mounts
            if not m.read_only
        }
        await run_all(self._anchor.root.open_permissions(key, stage="prepare") for key in sorted(writable))

    async def _prepare_volume(self, key: str, vol: TrialVolume) -> None:
        if vol.copy_from is not None:
            await self._seed_volume(key, vol.copy_from)
            return
        await self._anchor.root.mkdir(key, stage="prepare")
        if vol.owner is not None:
            await self._anchor.root.chown(key, *vol.owner, stage="prepare")

    async def _seed_volume(self, key: str, source: str) -> None:
        """Populate a shared volume from the task directory: pack locally, land one archive
        through the anchor, extract with the anchor's busybox, remove the archive."""
        data = await owned_io(pack_dir, self._plan.task_dir / source)
        await self._anchor.root.mkdir(key, stage="prepare")
        staging = f"{key}/_source.tar"
        await self._anchor.root.write(staging, data, mode=0o644, uid=0, gid=0, stage="prepare")
        try:
            result = await self._anchor.root.execute(
                (process.BUSYBOX, "tar", "-xf", self._anchor.root.path(staging), "-C", self._anchor.root.path(key)),
                timeout_s=self._settings.prepare_timeout_s,
                stage="prepare",
            )
            if result.exit_code != 0 or result.timed_out:
                raise FlotillaError(
                    f"volume source extraction exited {result.exit_code}: {result.stderr[-500:]!r}",
                    stage="prepare",
                    category=ErrorCategory.INVALID,
                    retryable=False,
                )
        finally:
            await self._anchor.root.remove(staging, stage="prepare")

    async def _upload(self) -> None:
        """Copy each unit's uploads into its sandbox, as that unit's own identity, all units at once."""
        await run_all(self._upload_unit(unit) for unit in sorted(self._plan.units))

    async def _upload_unit(self, unit: str) -> None:
        spec = self._plan.units[unit]
        if not spec.uploads:
            return
        unit_root = SandboxRoot(self._platform, self._handles[unit], "/", clock=self._clock)
        scratch_dir = RUNTIME_MOUNT if spec.readonly_rootfs else self._settings.scratch_dir
        # Within a unit the plan's order holds: an outer target is uploaded before a nested one.
        for upload in spec.uploads:
            source = None if upload.source is None else self._plan.task_dir / upload.source
            await unit_root.put_tree(
                source,
                upload.target.lstrip("/"),
                uid=spec.context.uid,
                gid=spec.context.gid,
                stage="upload",
                scratch_dir=scratch_dir,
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
        spec = self._specs[unit]
        if spec.readonly_rootfs:
            # A fresh directory per create attempt prevents a still-deleting predecessor
            # from sharing framework files with its replacement. The trial owns cleanup.
            base = volumes.trial_key(self._anchor.launch_id, self._trial_id)
            key = f"{base}/_runtime/{uuid.uuid4().hex}"
            await self._anchor.root.mkdir(key, stage="create")
            ctx = self._plan.units[unit].context
            await self._anchor.root.chown(key, ctx.uid, ctx.gid, stage="create")
            spec = replace(spec, volumes=(*spec.volumes, SharedVolume(key, RUNTIME_MOUNT, False)))
        handle = await self._reaper.create(self._trial_id, unit, spec)
        self._handles[unit] = handle
        await wait_running(
            self._platform, self._clock, handle.iid, stage="create", pending_limit_s=self._settings.pending_timeout_s
        )

    def _spec(self, unit: str) -> InstanceSpec:
        u = self._plan.units[unit]
        return InstanceSpec(
            image=u.image,
            entrypoint=ENTRYPOINT,
            labels=self._labels(unit),
            timeout_seconds=self._ttl,
            resources=u.resources,
            volumes=volumes.unit_volumes(
                self._plan,
                unit,
                share_release=self._settings.share_release,
                launch_id=self._anchor.launch_id,
                trial_id=self._trial_id,
            ),
            external=network.external_policy(self._plan, unit, self._settings.external),
            privileged=u.privileged_runtime,
            devices=u.devices,
            readonly_rootfs=u.readonly_rootfs,
            tmpfs_mounts=u.tmpfs_mounts,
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
