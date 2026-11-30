"""Renewable launch ownership and confined shared-storage operations."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import posixpath
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta

from flotilla.core import labels
from flotilla.core.errors import at_stage
from flotilla.core.waiting import Aborted, Backoff, Expired, step_towards, wait_running, within
from flotilla.platform.base import (
    WORK_ROOT,
    Clock,
    ErrorCategory,
    ExecOutcomeUnknown,
    ExecResult,
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    InstanceProfile,
    InstanceSpec,
    Platform,
    ProcessSpec,
    Resources,
    SharedVolume,
    Stage,
    StorageRoot,
    check_root_name,
    overlaps,
)

log = logging.getLogger(__name__)

# Environment for anchor commands: just enough to find the image's tools (process env is exactly ProcessSpec.env).
_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}

# The launch is lost this long before the anchor's TTL, measured from the send time of the last successful renewal:
# covers clock skew between the client's absolute expiry and the platform clock.
EXPIRY_MARGIN_S = 60.0

# The command service of an anchor can degrade for the rest of the launch's life while the control plane keeps
# renewing it, and every directory operation of the launch goes through that one instance. A healthy anchor loses
# a few requests a minute at most and a hiccup some forty in two minutes; a degraded one lost about sixty a minute
# for good, next to requests it still answered. An anchor with at least SICK_MIN_FAILURES lost requests in the last
# SICK_AFTER_S is replaced by a fresh instance on the same storage: requests that fail stay failed, later ones go to
# the replacement. One replaced less than REPLACE_MIN_INTERVAL_S ago is left alone, so an outage of the whole
# platform cannot cycle anchors.
SICK_AFTER_S = 600.0
SICK_MIN_FAILURES = 100
REPLACE_ATTEMPTS = 5
REPLACE_RETRY_S = 60.0
REPLACE_MIN_INTERVAL_S = 300.0


@dataclass(frozen=True)
class FileStat:
    """Metadata of one entry on shared storage (`Anchor.stat`)."""

    mode: int
    uid: int
    gid: int
    size: int


@dataclass(frozen=True)
class AnchorSettings:
    """Anchor image and timing parameters (`[reaper]`)."""

    image: str  # small flotilla-provided image (repo@sha256:...) with mkdir, rm, ls, chown, tar, cp
    # The anchor does not mount share; its resident command comes from the image. Tools the backend's per-exec
    # wrapper needs (OpenSandbox: `env -i`) must also be in the image at the unit path (`/.flotilla/bin/busybox`):
    # the wrapper path is deployment-wide config shared by all instances.
    entrypoint: tuple[str, ...] = ("/bin/sleep", "2147483647")
    mount_path: str = "/flotilla-root"  # mount point of the shared root inside the anchor
    # Named read-only input roots, each mounted at `<inputs_mount_path>/<name>`.
    inputs: tuple[str, ...] = ()
    inputs_mount_path: str = "/flotilla-inputs"
    resources: Resources = field(default_factory=lambda: Resources(cpu="0.5", memory="512Mi"))
    ttl_s: int = 600
    renew_interval_s: float = 30.0
    # G: renewal overdue this long pauses new creates and directory operations until a renewal succeeds. Running
    # trials continue; the launch is lost only `EXPIRY_MARGIN_S` before the TTL could expire the anchor.
    grace_s: float = 90.0
    retry_interval_s: float = 5.0  # retry interval after a failed renewal
    start_timeout_s: float = 600.0  # total for create, wait until exec-ready, wait until listed
    exec_timeout_s: float = 300.0  # per directory operation
    # Requests in flight to the anchor's command service. Its commands (Python verifiers, tar, cp) share a small
    # sandbox; an unbounded burst exhausts it and the command service stops answering. Excess requests queue here.
    concurrency: int = 16
    # Only the client's own anchor gets the operator-configured management profile; temporary ones get none.
    external: ExternalPolicy = field(default_factory=lambda: ExternalPolicy(mode="none"))
    management_mounts: tuple[SharedVolume, ...] = ()
    management_env: dict[str, str] = field(default_factory=dict)
    profile: InstanceProfile = "default"

    def __post_init__(self) -> None:
        if self.concurrency < 1:
            raise ValueError("concurrency must be positive")
        if not 0 < self.retry_interval_s <= self.renew_interval_s < self.grace_s < self.lost_after_s:
            raise ValueError(
                f"must satisfy 0 < retry_interval_s <= renew_interval_s < grace_s < ttl_s - {EXPIRY_MARGIN_S:g}"
            )
        if not posixpath.isabs(self.mount_path):
            raise ValueError(f"mount_path must be absolute: {self.mount_path!r}")
        occupied = [self.mount_path, "/.flotilla"]
        if self.inputs:
            for name in self.inputs:
                check_root_name(name)
                if name == WORK_ROOT:
                    raise ValueError("the work root is not an input root")
            if not posixpath.isabs(self.inputs_mount_path) or overlaps(self.inputs_mount_path, self.mount_path):
                raise ValueError("inputs_mount_path must be absolute and separate from mount_path")
            occupied.append(self.inputs_mount_path)
        for mount in self.management_mounts:
            if not mount.read_only or not mount.key or any(p in ("", ".", "..") for p in mount.key.split("/")):
                raise ValueError("management mounts require a relative storage key and read_only=true")
            path = mount.mount_path
            if not path.startswith("/") or path.startswith("//") or posixpath.normpath(path) != path:
                raise ValueError("management mount paths must be canonical absolute paths")
            if any(ord(c) < 32 for c in path + mount.key) or any(overlaps(path, other) for other in occupied):
                raise ValueError("management mounts must not overlap the storage root, tools, or each other")
            occupied.append(path)

    @property
    def lost_after_s(self) -> float:
        """Time since the last successful renewal send after which the launch is lost."""
        return self.ttl_s - EXPIRY_MARGIN_S


class Anchor:
    """A launch's anchor. Usable only after `start` returns: it can then run commands and appears in label listings."""

    def __init__(self, platform: Platform, clock: Clock, launch_id: str, settings: AnchorSettings) -> None:
        self.launch_id = launch_id
        self.deactivated = asyncio.Event()
        self._platform = platform
        self._clock = clock
        self._settings = settings
        self._handle: InstanceHandle | None = None
        self.creation_uncertain = False
        self._last_renewed = 0.0  # t0: send time of the last successful renewal (monotonic)
        self._resumed = asyncio.Event()  # replaced after each successful renewal; wakes `admit` waiters
        self._slots = asyncio.Semaphore(settings.concurrency)  # bounds requests to the command service
        self._pause_reported = False
        self._renewer: asyncio.Task[None] | None = None
        self._requests: deque[float] = deque()  # completion time of each request lost in the last SICK_AFTER_S
        self._replacing: asyncio.Task[None] | None = None
        self._replaced_at: float | None = None  # t of the last adoption of a replacement
        self._started = False
        self._ready = False
        self._closed = False

    @property
    def iid(self) -> str | None:
        return self._handle.iid if self._handle else None

    async def start(self) -> None:
        """Create the anchor and wait until it can run commands and is listed (only then is the launch dir created).

        On failure or cancellation, stop renewal and delete the anchor; one that cannot be deleted expires by TTL and,
        having no launch directory, never becomes a gc candidate.
        """
        if self._started:
            raise RuntimeError("anchor can only be started once")
        self._started = True
        try:
            await within(self._clock, self._settings.start_timeout_s, self._start())
        except BaseException as exc:
            await self.close()
            if isinstance(exc, Expired):
                raise FlotillaError(
                    f"anchor {self.launch_id} not ready within {self._settings.start_timeout_s}s",
                    stage="prepare",
                    category=ErrorCategory.CAPACITY,
                    retryable=True,
                ) from exc
            raise
        self._ready = True

    async def close(self) -> None:
        """Stop renewal and delete the anchor. All later directory operations are refused. Idempotent."""
        if self._closed:
            return
        self._closed = True
        if self._renewer is not None and not self._renewer.done():
            self._renewer.cancel()
            await asyncio.wait({self._renewer})
        if self._replacing is not None and not self._replacing.done():  # its start deletes what it created
            self._replacing.cancel()
            await asyncio.wait({self._replacing})
        if self._handle is not None:
            try:
                await self._platform.delete(self._handle.iid)
            except FlotillaError as exc:
                log.warning("Deleting anchor %s failed, leaving it to the platform TTL: %s", self._handle.iid, exc)

    def ensure_alive(self, stage: Stage) -> None:
        """Raises `lost` if the launch is deactivated or the anchor is closed. A paused launch is still alive."""
        if not self._ready:
            raise RuntimeError("anchor has not finished starting")
        if not self._alive():
            raise self.lost(stage)

    @property
    def paused(self) -> bool:
        """Renewal is overdue by at least G but the anchor cannot have expired yet."""
        return self._alive() and self._clock.monotonic() - self._last_renewed >= self._settings.grace_s

    async def admit(self, stage: Stage) -> None:
        """Call before each create request and directory operation: waits while the launch is paused and raises
        `lost` once it is deactivated or the anchor is closed.

        A renewal that succeeds before the TTL proves the anchor never left the label listing, so GC never saw
        this launch as an orphan and resuming is safe.
        """
        while True:
            self.ensure_alive(stage)
            if not self.paused:
                return
            resumed = self._resumed
            left = self._last_renewed + self._settings.lost_after_s - self._clock.monotonic()
            with contextlib.suppress(Expired, Aborted):
                await within(self._clock, max(0.0, left), resumed.wait(), abort=(self.deactivated,))

    def lost(self, stage: Stage) -> FlotillaError:
        """Error reported on `stage` once this launch is deactivated."""
        return FlotillaError(
            f"launch {self.launch_id} is deactivated (no anchor renewal before its TTL, or anchor closed)",
            stage=stage,
            category=ErrorCategory.LOST,
            retryable=True,
        )

    def _alive(self) -> bool:
        if self._closed or self.deactivated.is_set():
            return False
        if self._clock.monotonic() - self._last_renewed >= self._settings.lost_after_s:
            self._deactivate(f"no successful renewal for {self._settings.lost_after_s:g}s")
            return False
        return True

    def _deactivate(self, why: str) -> None:
        if self.deactivated.is_set():
            return
        log.error("launch %s permanently deactivated: %s", self.launch_id, why)
        self.deactivated.set()
        if self._renewer is not None and self._renewer is not asyncio.current_task():
            self._renewer.cancel()
        if self._replacing is not None:
            self._replacing.cancel()

    async def mkdir(self, key: str, *, stage: Stage) -> None:
        await self._run(("mkdir", "-p", "--", self._path(key)), stage)

    async def remove(self, key: str, *, stage: Stage) -> None:
        if not key:
            raise ValueError("refusing to remove the shared root itself")
        await self._run(("rm", "-rf", "--", self._path(key)), stage)

    async def chown(self, key: str, uid: int, gid: int, *, stage: Stage) -> None:
        """Change the directory's own owner to `uid:gid` (non-recursive; volumes without initial content use the
        manifest owner)."""
        await self._run(("chown", f"{uid}:{gid}", "--", self._path(key)), stage)

    def path(self, key: str, *, root: StorageRoot = "work") -> str:
        """Path in the trusted management instance, not a workload-visible path."""
        return self._path(key, root)

    async def execute(self, argv: tuple[str, ...], *, timeout_s: float, stage: Stage) -> ExecResult:
        """Run a configured management tool with an explicit, bounded lifetime."""
        return await self._run(argv, stage, timeout_s=timeout_s, env={**_ENV, **self._settings.management_env})

    async def upload(self, key: str, data: bytes, *, mode: int, uid: int, gid: int, stage: Stage) -> None:
        """Managed upload: write as root, then restore the target owner and mode. The parent must exist.

        The platform uid/gid is the actual writer identity; the local owner cannot write into root-created staging.
        chown may clear setuid/setgid, so chmod comes last.
        """
        await self.admit(stage)
        assert self._handle is not None
        try:
            async with self._slots:
                await self._request(
                    lambda: self._platform.write_file(self._current(), self._path(key), data, mode=mode, uid=0, gid=0)
                )
        except FlotillaError as exc:
            raise at_stage(exc, stage) from exc
        if (uid, gid) != (0, 0):
            await self.chown(key, uid, gid, stage=stage)
            await self.chmod(key, mode, stage=stage)

    async def download(self, key: str, *, stage: Stage) -> bytes:
        """Read back `key` from shared storage."""
        self.ensure_alive(stage)
        try:
            async with self._slots:
                return await self._request(lambda: self._platform.read_file(self._current(), self._path(key)))
        except FlotillaError as exc:
            raise at_stage(exc, stage) from exc

    async def read_image_file(self, path: str, *, stage: Stage) -> bytes:
        """Read a file shipped in the Anchor image itself, never a path on a storage mount."""
        s = self._settings
        mounts = (s.mount_path, s.inputs_mount_path)
        normalized = posixpath.normpath(path)
        if (
            normalized != path
            or not posixpath.isabs(path)
            or any(path == mount or path.startswith(mount.rstrip("/") + "/") for mount in mounts)
        ):
            raise ValueError(f"not an Anchor image path: {path!r}")
        self.ensure_alive(stage)
        try:
            async with self._slots:
                return await self._request(lambda: self._platform.read_file(self._current(), path))
        except FlotillaError as exc:
            raise at_stage(exc, stage) from exc

    async def rename(self, src_key: str, dest_key: str, *, stage: Stage) -> None:
        """Atomic rename (staging -> final directory). Fails without overwriting if the target exists.

        `mv -n` **silently succeeds** when the target exists (exit 0, nothing moved; verified on BusyBox 1.36), so the
        exit code is not enough: check that the source is gone afterwards. Otherwise a concurrent second publisher
        would think the rename succeeded and write its own digest to the manifest while the final directory holds
        someone else's content.
        """
        if not src_key or not dest_key:
            raise ValueError("neither end of rename may be the shared root itself")
        # `mv -T` treats the target as a file, not "move into directory"; `-n` does not overwrite an existing target.
        await self._run(("mv", "-Tn", "--", self._path(src_key), self._path(dest_key)), stage)
        if await self.exists(src_key, stage=stage):
            raise FlotillaError(
                f"rename had no effect: {src_key} still exists (target {dest_key} already exists)",
                stage=stage,
                category=ErrorCategory.INVALID,
                retryable=False,
            )

    async def exists(self, key: str, *, stage: Stage, root: StorageRoot = "work") -> bool:
        """Whether `key` exists.

        Uses `ls -d` (an applet in the anchor image) rather than `test`: the latter is not in the image, and 127 would
        be misread as "missing". Only "command ran but reported No such file" counts as missing; any other non-zero
        exit raises as a fault instead of being taken as an answer.
        """
        result = await self._run(("ls", "-d", "--", self._path(key, root)), stage, read_only=True, check=False)
        if result.exit_code == 0:
            return True
        stderr = result.stderr.decode(errors="replace")
        if "No such file" in stderr or ("not found" in stderr and self._path(key, root) in stderr):
            return False
        raise FlotillaError(
            f"anchor ls -d {self._path(key, root)} exited {result.exit_code}: {stderr.strip()[-300:]}",
            stage=stage,
            category=ErrorCategory.TRANSIENT,
            retryable=True,
        )

    async def open_permissions(self, key: str, *, stage: Stage) -> None:
        """Make `key` and its contents readable and writable by every identity (`chmod -R a+rwX`).

        Root of a privileged-runtime instance (sysbox user namespace) is not the storage owner of anchor-created
        content, so default 755/644 content is read-only to it; the platform has no inheritable default ACL.
        """
        await self._run(("chmod", "-R", "a+rwX", "--", self._path(key)), stage)

    async def chmod(self, key: str, mode: int, *, stage: Stage) -> None:
        """Set the permission bits of `key` (restores mode after publishing)."""
        await self._run(("chmod", f"{mode:04o}", "--", self._path(key)), stage)

    async def stat(self, key: str, *, stage: Stage) -> FileStat:
        """Read numeric metadata without losing special permission bits.

        Retries the transport when the outcome is unknown or transiently failed: `stat` is side-effect-free, so
        an unknown response can safely be repeated for this read (Runtime_API.md documents the cap: five
        attempts, 0.5/1/2/4 second delays, 30-second retry-admission window). Command exit failures and
        malformed output are not retried. Cancellation or anchor deactivation interrupts the recovery wait.
        """
        deadline = self._clock.monotonic() + 30.0
        delays = (0.5, 1.0, 2.0, 4.0)
        result: ExecResult | None = None
        for attempt in range(5):
            try:
                result = await self._run(
                    ("/.flotilla/bin/busybox", "stat", "-c", "%a %u %g %s", "--", self._path(key)),
                    stage,
                    read_only=True,
                    check=False,
                )
            except FlotillaError as exc:
                # `_run` restages the error (a copy when the stage differs) with the original as `__cause__`; an
                # unknown command outcome is recognizable in either form.
                unknown = isinstance(exc, ExecOutcomeUnknown) or isinstance(exc.__cause__, ExecOutcomeUnknown)
                recoverable = unknown or (
                    exc.retryable and exc.category in (ErrorCategory.TRANSIENT, ErrorCategory.RATE_LIMITED)
                )
                if not recoverable:
                    raise
                # This bounds retry admission, not the duration of an in-flight remote call.
                if attempt < len(delays) and self._clock.monotonic() + delays[attempt] < deadline:
                    try:
                        await within(self._clock, None, self._clock.sleep(delays[attempt]), abort=(self.deactivated,))
                    except Aborted:
                        raise self.lost(stage) from None
                    if self._clock.monotonic() < deadline:
                        continue
                exc.add_note(
                    f"stat transport recovery exhausted after {attempt + 1} attempts (5 attempts / 30s admission limit)"
                )
                raise
            else:
                if attempt:
                    log.warning("Anchor stat transport recovered after %d attempts", attempt + 1)
                break
        assert result is not None
        if result.timed_out:
            raise FlotillaError("anchor stat timed out", stage=stage, category=ErrorCategory.TRANSIENT, retryable=True)
        if result.exit_code != 0:
            stderr = result.stderr.decode(errors="replace").strip()[-300:]
            raise FlotillaError(
                f"anchor stat {self._path(key)} exited {result.exit_code}: {stderr}",
                stage=stage,
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            )
        try:
            mode, uid, gid, size = result.stdout.decode("ascii").split()
            values = FileStat(int(mode, 8), int(uid), int(gid), int(size))
            if not 0 <= values.mode <= 0o7777 or min(values.uid, values.gid, values.size) < 0:
                raise ValueError("invalid numeric metadata")
            return values
        except (UnicodeError, ValueError) as exc:
            raise FlotillaError(
                "anchor returned invalid stat metadata",
                stage=stage,
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            ) from exc

    async def listdir(self, key: str, *, stage: Stage) -> list[str]:
        result = await self._run(("ls", "-1A", "--", self._path(key)), stage)
        return result.stdout.decode().splitlines()

    def _path(self, key: str, root: StorageRoot = "work") -> str:
        """Volume key -> absolute path inside the anchor. Keys are relative to the shared root without `..`;
        the empty string is the shared root. Only reads may address the read-only input root."""
        parts = key.split("/") if key else []
        if any(p in ("", ".", "..") for p in parts):
            raise ValueError(f"invalid volume key: {key!r}")
        s = self._settings
        if root == WORK_ROOT:
            return posixpath.join(s.mount_path, *parts)
        if root not in s.inputs:
            raise ValueError(f"the anchor does not mount storage root {root!r}")
        return posixpath.join(s.inputs_mount_path, root, *parts)

    async def _run(
        self,
        argv: tuple[str, ...],
        stage: Stage,
        *,
        timeout_s: float | None = None,
        env: dict[str, str] | None = None,
        read_only: bool = False,
        check: bool = True,
    ) -> ExecResult:
        """Run one anchor command once. `read_only` refuses (instead of waiting) while the launch is paused;
        `check=False` returns a non-zero exit to the caller, which interprets the exit code itself (`stat`,
        `exists`). Transport errors are staged and raised; only `stat` retries them."""
        if read_only:
            self.ensure_alive(stage)
        else:
            await self.admit(stage)
        assert self._handle is not None
        proc = ProcessSpec(
            argv=argv,
            uid=0,
            gid=0,
            cwd="/",
            env=_ENV if env is None else env,
            timeout_s=self._settings.exec_timeout_s if timeout_s is None else timeout_s,
        )
        try:
            result = await within(self._clock, None, self._exec(proc), abort=(self.deactivated,))
        except Aborted:
            raise self.lost(stage) from None
        except FlotillaError as exc:
            raise at_stage(exc, stage) from exc
        if check and result.exit_code != 0:
            stderr = result.stderr.decode(errors="replace").strip()[-500:]
            raise FlotillaError(
                f"anchor command {' '.join(argv)} exited {result.exit_code}: {stderr}",
                stage=stage,
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            )
        return result

    async def _exec(self, proc: ProcessSpec) -> ExecResult:
        async with self._slots:
            return await self._request(lambda: self._platform.exec(self._current(), proc))

    def _current(self) -> InstanceHandle:
        assert self._handle is not None
        return self._handle

    async def _request[T](self, send: Callable[[], Awaitable[T]]) -> T:
        """One request to the anchor's command service; a lost one counts towards replacing the anchor."""
        try:
            result = await send()
        except FlotillaError as exc:
            # Only a lost response or a transport failure leaves the service unanswered; any other error is its answer.
            if isinstance(exc, ExecOutcomeUnknown) or (exc.retryable and exc.category is ErrorCategory.TRANSIENT):
                self._lost()
            raise
        return result

    def _lost(self) -> None:
        now = self._clock.monotonic()
        self._requests.append(now)
        while self._requests and self._requests[0] <= now - SICK_AFTER_S:
            self._requests.popleft()
        if len(self._requests) < SICK_MIN_FAILURES or self._replacing is not None:
            return
        # A pause (renewal overdue) may be the whole platform and is left to the TTL logic.
        if self.paused or self._closed or self.deactivated.is_set():
            return
        if self._replaced_at is not None and now - self._replaced_at < REPLACE_MIN_INTERVAL_S:
            return
        log.error(
            "anchor %s lost %d requests in %.0fs; replacing it", self._current().iid, len(self._requests), SICK_AFTER_S
        )
        self._replacing = asyncio.create_task(self._replace())
        self._replacing.add_done_callback(self._replaced)

    def _replaced(self, task: asyncio.Task[None]) -> None:
        self._replacing = None
        if not task.cancelled() and task.exception() is not None:
            log.error("Replacing anchor %s failed: %r", self.launch_id, task.exception())

    async def _replace(self) -> None:
        old = self._current()
        for attempt in range(1, REPLACE_ATTEMPTS + 1):
            if self._closed or self.deactivated.is_set():
                return
            replacement = Anchor(self._platform, self._clock, self.launch_id, self._settings)
            try:
                await replacement.start()
            except FlotillaError as exc:
                log.warning("anchor %s: replacement %d/%d could not start: %s", old.iid, attempt, REPLACE_ATTEMPTS, exc)
                if attempt < REPLACE_ATTEMPTS:
                    await self._clock.sleep(REPLACE_RETRY_S)
                continue
            if self._closed or self.deactivated.is_set():
                await replacement.close()
                return
            await self._adopt(replacement)
            log.warning("anchor %s replaced by %s", old.iid, self._current().iid)
            try:
                await self._platform.delete(old.iid)
            except FlotillaError as exc:
                log.warning("Deleting the replaced anchor %s failed, leaving it to the platform TTL: %s", old.iid, exc)
            return
        log.error("anchor %s lost its requests and none of %d replacements could start", old.iid, REPLACE_ATTEMPTS)

    async def _adopt(self, replacement: Anchor) -> None:
        """Take over the replacement's instance and renewal clock; this anchor's renewer continues from there."""
        renewers = {t for anchor in (self, replacement) if (t := anchor._renewer) is not None}
        for renewer in renewers:
            renewer.cancel()
        self._handle, self._last_renewed = replacement._handle, replacement._last_renewed
        self._pause_reported = False
        self._requests.clear()
        self._replaced_at = self._clock.monotonic()
        self._renewer = asyncio.create_task(self._renew_loop())
        await asyncio.wait(renewers)

    async def _start(self) -> None:
        s = self._settings
        spec = InstanceSpec(
            image=s.image,
            entrypoint=s.entrypoint,
            labels=labels.anchor_labels(self.launch_id),
            timeout_seconds=s.ttl_s,
            resources=s.resources,
            volumes=(
                SharedVolume(key="", mount_path=s.mount_path, read_only=False),
                *(
                    SharedVolume(
                        key="", mount_path=posixpath.join(s.inputs_mount_path, name), read_only=True, root=name
                    )
                    for name in s.inputs
                ),
                *s.management_mounts,
            ),
            external=s.external,
            profile=s.profile,
        )
        sent = self._clock.monotonic()
        # Keep this at the request boundary: the outer startup deadline can
        # turn a cancelled, already-sent create into a capacity error.
        self.creation_uncertain = True
        try:
            self._handle = await self._platform.create(spec)
        except FlotillaError as exc:
            if exc.category is not ErrorCategory.TRANSIENT:
                self.creation_uncertain = False
            raise
        else:
            self.creation_uncertain = False
        # The platform accepts the request somewhere in [sent, returned]: TTL and grace use the early end (deactivation
        # can only be early); the listing deadline uses the late end (it counts from arrival; backends may queue or
        # retry, really sending after `sent`).
        returned = self._clock.monotonic()
        self._last_renewed = sent
        self._renewer = asyncio.create_task(self._renew_loop())
        await wait_running(self._platform, self._clock, self._handle.iid, stage="prepare")
        await self._wait_listed(returned)
        await self._wait_executable()
        if not self._alive():  # create or waits outlasted the renewal deadline: launch is unusable
            raise FlotillaError(
                f"anchor {self.launch_id} went {self._settings.lost_after_s:g}s without renewal during startup",
                stage="prepare",
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            )

    async def _wait_executable(self) -> None:
        """Running/listed need not mean the command service is ready yet.

        Only this side-effect-free probe is retried, under start's existing
        deadline and renewal/deactivation guard. Never replay directory/compiler
        commands: a failed response may still mean their side effects occurred.
        """
        assert self._handle is not None
        proc = ProcessSpec(argv=("true",), uid=0, gid=0, cwd="/", env=_ENV, timeout_s=10)
        backoff = Backoff(1.0, cap=8.0)
        while True:
            if not self._alive():
                raise self.lost("prepare")
            try:
                result = await within(
                    self._clock, None, self._platform.exec(self._handle, proc), abort=(self.deactivated,)
                )
            except Aborted:
                raise self.lost("prepare") from None
            except FlotillaError as exc:
                # A lost response to `true` is safe to repeat even when the
                # command transport conservatively marks its outcome unknown.
                if exc.category is not ErrorCategory.TRANSIENT or (
                    not exc.retryable and not isinstance(exc, ExecOutcomeUnknown)
                ):
                    raise at_stage(exc, "prepare") from exc
            else:
                if result.exit_code != 0 or result.timed_out:
                    raise FlotillaError(
                        "anchor command readiness probe failed",
                        stage="prepare",
                        category=ErrorCategory.INVALID,
                        retryable=False,
                    )
                return
            await self._clock.sleep(backoff.next())

    async def _wait_listed(self, returned: float) -> None:
        """Wait for the anchor to appear in label listings. The platform guarantees it appears within
        `list_visibility_s` after the create request is sent."""
        assert self._handle is not None
        deadline = returned + self._platform.caps.list_visibility_s
        backoff = Backoff(1.0, cap=8.0)
        while True:
            issued = self._clock.monotonic()
            try:
                listed = await self._platform.list(labels.anchor_labels(self.launch_id))
            except FlotillaError as exc:
                if not exc.retryable:
                    raise at_stage(exc, "prepare") from exc
                log.debug("Listing anchors failed, retrying: %s", exc)
            else:
                if any(st.iid == self._handle.iid for st in listed):
                    return
                if issued >= deadline:
                    raise FlotillaError(
                        f"anchor {self._handle.iid} not listed after list_visibility_s (list visibility violated)",
                        stage="prepare",
                        category=ErrorCategory.TRANSIENT,
                        retryable=True,
                    )
            await self._clock.sleep(step_towards(self._clock.monotonic(), deadline, backoff.next()))

    async def _renew_loop(self) -> None:
        assert self._handle is not None
        s = self._settings
        next_at = self._last_renewed + s.renew_interval_s
        try:
            while True:
                lost_at = self._last_renewed + s.lost_after_s
                await self._clock.sleep(max(0.0, min(next_at, lost_at) - self._clock.monotonic()))
                if not self._alive():
                    return
                if self.paused and not self._pause_reported:
                    self._pause_reported = True
                    log.warning(
                        "launch %s paused: no successful anchor renewal for %.0fs; lost in %.0fs",
                        self.launch_id,
                        self._clock.monotonic() - self._last_renewed,
                        lost_at - self._clock.monotonic(),
                    )
                sent = self._clock.monotonic()
                expires = self._clock.now() + timedelta(seconds=s.ttl_s)
                try:
                    # One stuck request may hold at most G and never past the loss deadline.
                    await within(
                        self._clock, min(lost_at - sent, s.grace_s), self._platform.renew(self._handle.iid, expires)
                    )
                except Expired:
                    if not self._alive():
                        return
                    log.warning("Anchor renewal request did not return, retrying in %ss", s.retry_interval_s)
                    next_at = self._clock.monotonic() + s.retry_interval_s
                except Exception as exc:
                    if isinstance(exc, FlotillaError) and exc.category is ErrorCategory.NOT_FOUND:
                        self._deactivate("anchor no longer exists")
                        return
                    # Other failures (incl. unmapped backend exceptions) only miss this renewal: retry within grace.
                    log.warning("Anchor renewal failed, retrying in %ss: %r", s.retry_interval_s, exc)
                    next_at = self._clock.monotonic() + s.retry_interval_s
                else:
                    if self._pause_reported:
                        self._pause_reported = False
                        log.warning("launch %s resumed after anchor renewal succeeded", self.launch_id)
                    self._last_renewed = sent
                    next_at = sent + s.renew_interval_s
                    resumed, self._resumed = self._resumed, asyncio.Event()
                    resumed.set()
        except Exception:  # only bugs in this loop itself; renewal must not stop silently
            log.exception("Anchor renewal loop exited unexpectedly")
            self._deactivate("renewal loop exited unexpectedly")
