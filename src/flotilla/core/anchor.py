"""Renewable launch ownership, and the shared-storage roots of the anchor instance."""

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
from flotilla.core.waiting import Aborted, Backoff, Expired, step_towards, wait_running, within
from flotilla.platform.base import (
    WORK_ROOT,
    Clock,
    ErrorCategory,
    ExecOutcomeUnknown,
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
    at_stage,
    check_root_name,
    overlaps,
)
from flotilla.platform.sandbox_root import SandboxRoot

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
    # Requests in flight to the anchor's command service. Its commands (`ls`, `mkdir` and `rm` on the launch
    # directory) share a small sandbox; an unbounded burst exhausts it and the command service stops answering.
    # Excess requests queue here.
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
    """A launch's anchor. Usable only after `start` returns: it can then run commands and appears in label listings.

    It holds the launch's lease on shared storage and hands out the storage as `root` (and `input_root`), file
    roots bound to the live instance; their requests go through this lease.
    """

    def __init__(self, platform: Platform, clock: Clock, launch_id: str, settings: AnchorSettings) -> None:
        self.launch_id = launch_id
        self.deactivated = asyncio.Event()
        self._platform = platform
        self._clock = clock
        self._settings = settings
        self._handle: InstanceHandle | None = None
        self._root: SandboxRoot | None = None
        self._input_roots: dict[str, SandboxRoot] = {}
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

    @property
    def settings(self) -> AnchorSettings:
        """Image, entrypoint, resources and mount path of the launch's storage sandbox."""
        return self._settings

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
        self._root = self._sandbox_root(self._settings.mount_path)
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

    def _current(self) -> InstanceHandle:
        assert self._handle is not None
        return self._handle

    @property
    def root(self) -> SandboxRoot:
        """The work root as mounted in the current anchor instance. Usable only after `start` returns."""
        if self._root is None:
            raise RuntimeError("anchor has not finished starting")
        return self._root

    def input_root(self, name: str) -> SandboxRoot:
        """Read-only input root `name` as mounted in the current anchor instance."""
        if name not in self._settings.inputs:
            raise ValueError(f"the anchor does not mount storage root {name!r}")
        root = self._input_roots.get(name)
        if root is None:
            root = self._input_roots[name] = self._sandbox_root(posixpath.join(self._settings.inputs_mount_path, name))
        return root

    def _sandbox_root(self, prefix: str) -> SandboxRoot:
        s = self._settings
        return SandboxRoot(
            self._platform,
            self._current(),
            prefix,
            clock=self._clock,
            lease=self,
            timeout_s=s.exec_timeout_s,
            tool_env=s.management_env,
            label="anchor",
        )

    async def until_lost[T](self, aw: Awaitable[T], stage: Stage) -> T:
        try:
            return await within(self._clock, None, aw, abort=(self.deactivated,))
        except Aborted:
            raise self.lost(stage) from None

    async def send[T](self, request: Callable[[], Awaitable[T]]) -> T:
        """One request to the anchor, bounded by `concurrency`; a lost one counts towards replacing the anchor."""
        async with self._slots:
            return await self._request(request)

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
        for root in (self._root, *self._input_roots.values()):
            if root is not None:
                root.handle = self._current()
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
