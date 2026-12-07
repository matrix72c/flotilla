"""Owned in-memory resources and injected clocks; unknown shell operations fail."""

from __future__ import annotations

import asyncio
import heapq
import io
import posixpath
import re
import tarfile
from collections import Counter, defaultdict, deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from flotilla import _io
from flotilla.platform.base import (
    WORK_ROOT,
    Capabilities,
    Clock,
    ErrorCategory,
    ExecAttempt,
    ExecOutcomeUnknown,
    ExecResult,
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    InstanceSpec,
    InstanceState,
    InstanceStatus,
    MainState,
    ProcessSpec,
    ProcessStatus,
    SharedVolume,
    TmpfsMount,
    Topology,
    refused_before_effect,
)
from flotilla.platform.fileroot import (
    FileKind,
    FileRoot,
    FileStat,
    excluded,
    key_parts,
    readable_mode,
    scan_tree,
    unpack_dir,
)
from flotilla.platform.toolkit import BUSYBOX as _BUSYBOX

# Kubernetes label value: empty, or starts and ends with an alphanumeric, with -_. allowed in between (length is checked
# separately against `Capabilities.max_label_value_len`).
_LABEL_VALUE = re.compile(r"(?:[A-Za-z0-9](?:[-A-Za-z0-9_.]*[A-Za-z0-9])?)?")

# Programmable exec behavior: given instance iid and process spec, return the foreground execution result.
ExecHandler = Callable[[str, ProcessSpec], ExecResult]

# The method names of `Platform`. Fault injection and call counting are keyed by them, so mypy catches a misspelled
# method name instead of the fault silently never firing.
PlatformMethod = Literal[
    "create",
    "get",
    "delete",
    "list",
    "renew",
    "exec",
    "spawn",
    "start",
    "state",
    "stop",
    "status",
    "output",
    "stop_process",
    "make_dir",
    "write_file",
    "read_file",
    "connect",
    "set_egress",
]


def _default_exec_handler(iid: str, proc: ProcessSpec) -> ExecResult:
    if proc.argv in (("true",), (_BUSYBOX, "true")):
        return ExecResult(0, b"", b"")
    raise AssertionError(f"unconfigured fake execution: {proc.argv!r}")


def _read_only() -> FlotillaError:
    return FlotillaError("read-only file system", category=ErrorCategory.INVALID, retryable=False)


def _has_short_flag(argv: tuple[str, ...], flag: str) -> bool:
    """Whether argv contains the short option `flag` (`-d`, `-dl` and `-Tn` all count).

    Real tools bundle short options into clusters (`ls -d`, `mv -Tn`), so a plain `"-d" in argv` check is not enough.
    """
    return any(arg.startswith("-") and not arg.startswith("--") and flag in arg[1:] for arg in argv)


class ManualClock:
    """Virtual clock: time only moves on `await advance()`, and `sleep` waits on virtual time.

    Satisfies the `flotilla.platform.base.Clock` protocol. `now()` is a fixed epoch plus the elapsed seconds,
    `monotonic()` returns the elapsed seconds, and `sleep(s)` waits until virtual time has advanced by s.

    **`advance` is a coroutine that drives woken coroutines to their next suspension point before returning**, so tests
    can simply `await clock.advance(W)` and then assert, without manually draining via `await asyncio.sleep(0)`.
    Advancing happens in steps: virtual time moves deadline by deadline, and woken coroutines resume at the **correct**
    virtual time (so a periodic timer can fire several times within one `advance`, e.g. a 30s renewal fires 3 times
    within `advance(90)`).
    """

    # Maximum event loop yields per step. Normally pumping stops as soon as the ready queue is empty (see `_pump`); this
    # cap only guards against a coroutine spinning on sleep(0) and stalling the advance.
    _PUMP_LIMIT = 10_000

    def __init__(self, *, epoch: datetime | None = None) -> None:
        self._epoch = epoch or datetime(2026, 1, 1, tzinfo=UTC)
        self._elapsed = 0.0
        # Waiter heap: (wake time, sequence number, event). The sequence number makes wake order deterministic for equal
        # times.
        self._waiters: list[tuple[float, int, asyncio.Event]] = []
        self._seq = 0

    def now(self) -> datetime:
        return self._epoch + timedelta(seconds=self._elapsed)

    def monotonic(self) -> float:
        return self._elapsed

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)  # Same as asyncio.sleep(0): yield once without advancing virtual time
            return
        event = asyncio.Event()
        deadline = self._elapsed + seconds
        heapq.heappush(self._waiters, (deadline, self._seq, event))
        self._seq += 1
        try:
            await event.wait()
        finally:
            event.set()  # Invalidate the heap entry on cancellation: set entries are not waiters and are skipped

    async def advance(self, seconds: float) -> None:
        """Advance virtual time by `seconds`, waking due `sleep`s and driving woken coroutines to their next await."""
        if seconds < 0:
            raise ValueError("cannot advance clock backwards")
        target = self._elapsed + seconds
        while True:
            # Before each time step, let coroutines ready at the current time run to their suspension points: freshly
            # created tasks register their sleeps here (counted from now), and woken coroutines resume at their
            # deadlines and may register new sleeps.
            await self._pump()
            deadline = self._next_deadline()
            if deadline is None or deadline > target:
                break
            self._elapsed = max(self._elapsed, deadline)  # long-expired waiters may follow a jump: never go back
            while self._waiters and self._waiters[0][0] <= deadline:
                _, _, event = heapq.heappop(self._waiters)
                event.set()
        self._elapsed = target

    async def run[T](self, aw: Awaitable[T], *, limit: float = 86400.0) -> T:
        """Run `aw` to completion, jumping virtual time straight to the next due `sleep` each time (no real waiting).

        Core operations often involve backoff and rate limiting; tests use this instead of manual `advance`. Raises
        `RuntimeError` (deadlock) when `aw` waits on something other than virtual time and no `sleep` can wake it;
        raises `TimeoutError` if it is still unfinished after `limit` virtual seconds. With a resident periodic task
        (e.g. unit renewal) there is always a pending `sleep`, so a deadlock only shows up as the latter.
        """
        task = asyncio.ensure_future(aw)
        stop_at = self._elapsed + limit
        await self._pump()
        while not task.done():
            deadline = self._next_deadline()
            if deadline is None or deadline > stop_at:
                if await self._settle(task, rounds=100):
                    continue
                if deadline is None and self._next_deadline() is not None:
                    continue  # the worker thread's completion led to a sleep
                task.cancel()
                await asyncio.wait({task})
                if deadline is None:
                    raise RuntimeError("task is waiting on something other than virtual time, and no sleep can wake it")
                raise TimeoutError(f"task still unfinished after advancing virtual time by {limit}s")
            # A worker thread's completion is due long before any virtual deadline: let file work posted through
            # `owned_io` finish before the jump.
            if await self._drain_io(task):
                continue
            await self.advance(deadline - self._elapsed)
            if not task.done():
                # Advancing virtual time pumps only zero-delay callbacks; a worker thread
                # (`asyncio.to_thread`, the file-work helper) needs real wall time to post its
                # completion, which the pure virtual clock would otherwise spin straight past.
                await self._settle(task)
        return task.result()

    async def _drain_io[T](self, task: asyncio.Future[T]) -> bool:
        """Wait (real time, at most 10 s) while `owned_io` work is in flight, then pump. True when the work finished
        (something may now be ready before the next deadline) or `task` did."""
        if not _io.in_flight:
            return False
        for _ in range(10_000):
            if not _io.in_flight or task.done():
                break
            await asyncio.sleep(0.001)
        await self._pump()
        return task.done() or not _io.in_flight

    async def _settle[T](self, task: asyncio.Future[T], *, rounds: int = 5) -> bool:
        """Give real wall time for a pending worker-thread completion, then pump. True when `task` finished."""
        for _ in range(rounds):
            if task.done():
                return True
            await asyncio.sleep(0.001)
            await self._pump()
        return task.done()

    def jump(self, seconds: float) -> None:
        """Move the clock without waking any `sleep` or yielding: "time has passed, waiters not yet woken"."""
        if seconds < 0:
            raise ValueError("cannot advance clock backwards")
        self._elapsed += seconds

    def _next_deadline(self) -> float | None:
        """Deadline of the earliest still-pending `sleep`; invalidated (cancelled) entries are discarded first."""
        while self._waiters and self._waiters[0][2].is_set():
            heapq.heappop(self._waiters)
        return self._waiters[0][0] if self._waiters else None

    async def _pump(self) -> None:
        """Yield the event loop until no other coroutine is ready (all are waiting on virtual time or other events).

        Readiness is read from the event loop's ready queue `_ready`, an internal attribute of CPython's
        `BaseEventLoop`; test infrastructure uses it for deterministic "advance until truly quiescent" behavior, falling
        back to a fixed 64 rounds when unavailable.
        """
        ready = getattr(asyncio.get_running_loop(), "_ready", None)
        limit = self._PUMP_LIMIT if ready is not None else 64
        for _ in range(limit):
            await asyncio.sleep(0)
            if ready is not None and not ready:
                return


@dataclass
class _Fault:
    """One preset fault. `after_effect=True` means run the operation first, then raise (only meaningful for create)."""

    error: FlotillaError
    after_effect: bool = False


@dataclass
class _Process:
    pid: str
    spec: ProcessSpec
    running: bool = True
    exit_code: int | None = None
    error: str | None = None
    logs: bytes = b""  # combined output, read back through `process_logs`


@dataclass
class _Instance:
    iid: str
    spec: InstanceSpec
    status: InstanceStatus
    visible_at: float  # list shows it from this moment on (monotonic)
    expires_at: datetime | None
    files: dict[str, bytes] = field(default_factory=dict)
    dirs: set[str] = field(default_factory=set)
    processes: dict[str, _Process] = field(default_factory=dict)
    main_pid: str | None = None  # the main process `start` started
    topology: Topology | None = None  # topology applied by the most recent connect
    egress: ExternalPolicy | None = None  # set by `set_egress`; None is still the create-time policy
    reason: str | None = None


class FakePlatform:
    """In-memory `Platform` implementation. Satisfies the `flotilla.platform.base.Platform` protocol.

    Shares virtual time with the injected `ManualClock`. Instances, files and processes live in memory; errors are
    injected via `inject_fault`. Every method call is recorded in `self.calls` (a `Counter`) so core tests can assert "a
    call did not happen" (release does not call list, liveness confirmation does not call list). Test helpers:
    `instances()`, `finish_process()`, `set_process_logs()`, `set_status()`, `spec_of()`, `topology_of()`,
    `egress_of()`, `pids()`, `process_spec()`, `file()`, `lose_processes()`, `set_exec_handler()`, `set_latency()`,
    `clear_faults()`, `create_status`, `initial_files`, `on_create`, `calls`. `declared_ownership` is the
    deployment's `opensandbox.volume_ownership`: the classes of instance whose create declares mount point ownership.
    """

    def __init__(
        self,
        caps: Capabilities,
        *,
        clock: Clock | None = None,
        exec_handler: ExecHandler | None = None,
        declared_ownership: tuple[Literal["ordinary", "privileged"], ...] = (),
    ) -> None:
        self.caps = caps
        self.declared_ownership = declared_ownership
        self.clock = clock or ManualClock()
        self._exec_handler = exec_handler or _default_exec_handler
        # Once a SharedTree is installed, file reads and writes under an instance's volumes go to it.
        self.shared_tree: SharedTree | None = None
        self.tree_contents: dict[str, bytes] = {}  # file contents on the shared root (relative path -> content)
        self._instances: dict[str, _Instance] = {}
        self._faults: dict[PlatformMethod, deque[_Fault]] = defaultdict(deque)
        self._latency: dict[PlatformMethod, tuple[float, Literal["before", "after"]]] = {}
        self._iid_counter = 0
        self._pid_counter = 0
        #: Number of calls to each Platform method, for asserting call volume in tests.
        self.calls: Counter[PlatformMethod] = Counter()
        self.log: list[tuple[str, str | None]] = []
        self.connect_calls: list[tuple[dict[str, InstanceHandle], Topology]] = []
        #: Initial status of new instances.
        self.create_status = InstanceStatus.RUNNING
        #: Initial files of new instances (content already in the platform image, e.g. `/etc/hosts`).
        self.initial_files: dict[str, bytes] = {}
        #: Called once after each new instance is created (tests use it to inject per-unit state, e.g. make a unit fail
        #: on creation).
        self.on_create: Callable[[str, InstanceSpec], None] | None = None

    # ───────────────────────────── Test helpers ─────────────────────────────

    def inject_fault(self, method: PlatformMethod, error: FlotillaError, *, after_effect: bool = False) -> None:
        """Make the next call to `method` raise `error`. Multiple injections are consumed in order.

        `after_effect` is only meaningful for `create` (create the instance, then raise); using it on other methods
        raises `ValueError`.
        """
        if after_effect and method != "create":
            raise ValueError(f"after_effect is only meaningful for create, not {method!r}")
        self._faults[method].append(_Fault(error, after_effect))

    def clear_faults(self) -> None:
        """Discard all unconsumed preset faults (simulates platform recovery)."""
        self._faults.clear()

    def inject_create_then_fail(self, error: FlotillaError) -> None:
        """Next create really creates the instance, then raises `error`: accepted, response lost."""
        self.inject_fault("create", error, after_effect=True)

    def set_latency(
        self,
        method: PlatformMethod,
        seconds: float,
        *,
        phase: Literal["before", "after"] = "before",
    ) -> None:
        """Make each call to `method` take `seconds` of virtual time.

        `phase="before"`: the delay precedes the effect; the request reaches the platform late (backend queueing,
        backoff retries), and cancelling during it has no effect. `phase="after"`: the effect happens first, then the
        delay before returning; the platform has applied it but the response is slow, and cancelling during it leaves
        the effect in place. Preset faults are decided after the delay (`after_effect` faults are raised after the
        effect). `phase="after"` is only meaningful for `create`.
        """
        if phase == "after" and method != "create":
            raise ValueError(f"phase='after' is only meaningful for create, not {method!r}")
        self._latency[method] = (seconds, phase)

    def set_exec_handler(self, handler: ExecHandler) -> None:
        self._exec_handler = handler

    @property
    def exec_handler(self) -> ExecHandler:
        return self._exec_handler

    def instances(self) -> list[InstanceState]:
        """Snapshot of all live instances (not subject to the `list` visibility delay), for assertions."""
        return [self._snapshot(inst) for inst in self._instances.values()]

    def finish_process(self, iid: str, pid: str, exit_code: int, error: str | None = None) -> None:
        """Move a background process to exited, optionally with the exec daemon's reason for the exit."""
        proc = self._instances[iid].processes[pid]
        proc.running = False
        proc.exit_code = exit_code
        proc.error = error

    def set_process_logs(self, iid: str, pid: str, data: bytes) -> None:
        """Set a background process's combined output (what `process_logs` returns)."""
        self._instances[iid].processes[pid].logs = data

    def iids(self) -> list[str]:
        """IDs of currently existing (not deleted) instances, in creation order."""
        return list(self._instances)

    def pids(self, iid: str) -> list[str]:
        """IDs of background processes started on the instance, in start order."""
        return list(self._instances[iid].processes)

    def process_spec(self, iid: str, pid: str) -> ProcessSpec:
        """The `ProcessSpec` a background process was started with."""
        return self._instances[iid].processes[pid].spec

    def lose_processes(self, iid: str) -> None:
        """Drop all process records of the instance (after an exec daemon restart: `process_status` then finds none)."""
        self._instances[iid].processes.clear()

    def file(self, iid: str, path: str) -> bytes | None:
        """File content as the instance sees it, shared storage included (bypasses `read_file`; no call recorded,
        no fault injection)."""
        shared = self._shared(iid, path)
        if shared is not None:
            return self.tree_contents.get(shared[0])
        return self._instances[iid].files.get(path)

    def spec_of(self, iid: str) -> InstanceSpec:
        """The `InstanceSpec` the instance was created with."""
        return self._instances[iid].spec

    def topology_of(self, iid: str) -> Topology | None:
        """Topology most recently applied to the instance by `connect`; `None` if never connected."""
        return self._instances[iid].topology

    def egress_of(self, iid: str) -> ExternalPolicy:
        """The instance's current egress: the last `set_egress`, else the one it was created with."""
        instance = self._instances[iid]
        return instance.egress or instance.spec.external

    def set_status(self, iid: str, status: InstanceStatus, *, reason: str | None = None) -> None:
        """Overwrite instance status (simulates platform-side failure / termination, for core lost-detection tests)."""
        inst = self._instances[iid]
        inst.status = status
        inst.reason = reason

    # ───────────────────────────── Internals ─────────────────────────────

    async def _call(self, method: PlatformMethod, iid: str | None = None) -> _Fault | None:
        """Record one `method` call, apply its `phase="before"` latency, then pop its next preset fault (if any)."""
        self.calls[method] += 1
        self.log.append((method, iid))
        await self._delay(method, "before")
        queue = self._faults.get(method)
        if queue:
            return queue.popleft()
        return None

    async def _delay(self, method: PlatformMethod, phase: Literal["before", "after"]) -> None:
        latency = self._latency.get(method)
        if latency is not None and latency[1] == phase:
            await self.clock.sleep(latency[0])

    def _require(self, iid: str) -> _Instance:
        inst = self._instances.get(iid)
        if inst is None:
            raise FlotillaError(
                f"instance {iid} not found",
                category=ErrorCategory.NOT_FOUND,
                retryable=False,
            )
        return inst

    def _shared(self, iid: str, path: str) -> tuple[str, bool] | None:
        """Where `path` lands on shared storage for this instance, if a `SharedTree` is installed and a volume of
        the instance covers it."""
        return None if self.shared_tree is None else self.shared_tree.resolve(iid, path)

    @staticmethod
    def _local_tmpfs(inst: _Instance, path: str) -> TmpfsMount | None:
        """The tmpfs `path` lands on, if any; raise as the kernel would when it lands on a read-only filesystem."""

        def under(target: str) -> bool:
            return path == target or path.startswith(target.rstrip("/") + "/")

        if not (inst.spec.readonly_rootfs or inst.spec.tmpfs_mounts):
            return None
        tmpfs = next((m for m in inst.spec.tmpfs_mounts if under(m.mount_path)), None)
        mounts = sorted((m for m in inst.spec.mounts if under(m.mount_path)), key=lambda m: -len(m.mount_path))
        writable = not mounts[0].read_only if mounts else not inst.spec.readonly_rootfs
        if not writable and tmpfs is None and path != "/etc/hosts":
            raise _read_only()
        return tmpfs

    def _visible(self, inst: _Instance) -> bool:
        return self.clock.monotonic() >= inst.visible_at

    def _snapshot(self, inst: _Instance) -> InstanceState:
        return InstanceState(
            iid=inst.iid,
            status=inst.status,
            expires_at=inst.expires_at,
            labels=dict(inst.spec.labels),
            reason=inst.reason,
        )

    def _do_create(self, spec: InstanceSpec, *, arrived_at: float) -> InstanceHandle:
        iid = f"i{self._iid_counter}"
        self._iid_counter += 1
        expires_at = self.clock.now() + timedelta(seconds=spec.timeout_seconds)
        self._instances[iid] = _Instance(
            iid=iid,
            spec=spec,
            status=self.create_status,
            visible_at=arrived_at + self.caps.list_visibility_s,
            expires_at=expires_at,
            files=dict(self.initial_files),
        )
        # The platform creates the directory a volume mounts when it is missing; the owner is the volume's declared
        # one when this instance's create declares ownership, else root.
        klass = "privileged" if spec.privileged or spec.devices else "ordinary"  # OpenSandbox's privileged runtime
        declared = klass in self.declared_ownership
        if self.shared_tree is not None:
            self.shared_tree.mount_dirs(spec.mounts, declared)
        if self.on_create is not None:
            self.on_create(iid, spec)
        return InstanceHandle(iid=iid)

    # ───────────────────────────── Platform ─────────────────────────────

    async def create(self, spec: InstanceSpec) -> InstanceHandle:
        # Filesystem/device compatibility is decided by admission; the fake still checks what the
        # spec itself carries (TTL and label shape) the way a real backend would.
        max_ttl = self.caps.max_ttl_seconds
        if spec.timeout_seconds <= 0 or (max_ttl is not None and spec.timeout_seconds > max_ttl):
            raise FlotillaError(
                f"timeout {spec.timeout_seconds} out of range (max {max_ttl})",
                category=ErrorCategory.INVALID,
                retryable=False,
            )
        for key, value in spec.labels.items():
            if len(value) > self.caps.max_label_value_len or not _LABEL_VALUE.fullmatch(value):
                raise FlotillaError(
                    f"label {key}={value!r} is invalid",
                    category=ErrorCategory.INVALID,
                    retryable=False,
                )
        entry = len(self.log)
        fault = await self._call("create")
        if fault is not None and not fault.after_effect:
            raise fault.error
        handle = self._do_create(spec, arrived_at=self.clock.monotonic())
        self.log[entry] = ("create", handle.iid)
        await self._delay("create", "after")
        if fault is not None and fault.after_effect:
            raise fault.error
        return handle

    def forget_creates(self, labels: Mapping[str, str]) -> None:
        pass  # FakePlatform has no unresolved authentication metadata.

    async def get(self, iid: str) -> InstanceState:
        fault = await self._call("get", iid)
        if fault is not None:
            raise fault.error
        return self._snapshot(self._require(iid))

    async def aclose(self) -> None:
        pass

    async def delete(self, iid: str) -> None:
        fault = await self._call("delete", iid)
        if fault is not None:
            raise fault.error
        self._instances.pop(iid, None)  # missing counts as success

    async def list(self, labels: Mapping[str, str]) -> list[InstanceState]:
        fault = await self._call("list")
        if fault is not None:
            raise fault.error
        out: list[InstanceState] = []
        for inst in self._instances.values():
            if not self._visible(inst):
                continue
            if all(inst.spec.labels.get(k) == v for k, v in labels.items()):
                out.append(self._snapshot(inst))
        return out

    async def renew(self, iid: str, expires_at: datetime) -> None:
        fault = await self._call("renew", iid)
        if fault is not None:
            raise fault.error
        inst = self._require(iid)
        max_ttl = self.caps.max_ttl_seconds
        if max_ttl is not None and expires_at > self.clock.now() + timedelta(seconds=max_ttl):
            raise FlotillaError(
                f"expiresAt beyond max ttl {max_ttl}s",
                category=ErrorCategory.INVALID,
                retryable=False,
            )
        inst.expires_at = expires_at

    async def exec(
        self, handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None
    ) -> ExecResult:
        # Like the real channel, the command counts as sent once the call is in flight: latency is time in flight,
        # and only a fault that refuses the command before any effect takes that back. A `timeout_s` that passes
        # is not modelled here; tests patch `exec` where that result matters.
        if attempt is not None:
            attempt.sent = True
        fault = await self._call("exec", handle.iid)
        if fault is not None:
            if attempt is not None and refused_before_effect(fault.error):
                attempt.sent = False
            raise fault.error
        self._require(handle.iid)
        return self._exec_handler(handle.iid, proc)

    async def spawn(self, handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None) -> str:
        if attempt is not None:
            attempt.sent = True
        fault = await self._call("spawn", handle.iid)
        if fault is not None:
            raise fault.error
        inst = self._require(handle.iid)
        pid = f"p{self._pid_counter}"
        self._pid_counter += 1
        inst.processes[pid] = _Process(pid=pid, spec=proc)
        if (refused := self._redirect(inst, proc)) is not None:
            self.finish_process(handle.iid, pid, 1, refused)
        if attempt is not None:
            attempt.command_id = pid
        return pid

    def _redirect(self, inst: _Instance, proc: ProcessSpec) -> str | None:
        """Open `proc`'s redirections as the shell in front of it would, left to right: `stdin` must exist, and
        `stdout` and `stderr` are created empty. Returns the shell's complaint when one cannot be opened; the
        process then exits 1 without running, and nothing after the failed redirection is opened."""
        if proc.stdin is not None and self.file(inst.iid, proc.stdin) is None:
            return f"can't open {proc.stdin}: no such file"
        for path in (proc.stdout, proc.stderr):
            if path is None:
                continue
            shared = self._shared(inst.iid, path)
            if shared is not None:
                key, read_only = shared
                tree = self.shared_tree
                assert tree is not None
                if read_only:
                    return f"can't create {path}: read-only file system"
                self.tree_contents[key] = b""
                tree.files.add(key)
                tree.modes[key] = "0644"
                tree.owners[key] = f"{proc.uid}:{proc.gid}"
                continue
            try:
                self._local_tmpfs(inst, path)
            except FlotillaError:
                return f"can't create {path}: read-only file system"
            inst.files[path] = b""
        return None

    async def start(self, handle: InstanceHandle) -> None:
        """Start `InstanceSpec.main` as a process record (`main_pid` names it; `finish_process` ends it)."""
        fault = await self._call("start", handle.iid)
        if fault is not None:
            raise fault.error
        inst = self._require(handle.iid)
        main = inst.spec.main
        if main is None:
            return
        pid = f"p{self._pid_counter}"
        self._pid_counter += 1
        proc = ProcessSpec(argv=main.argv, uid=main.uid, gid=main.gid, cwd=main.cwd, env=main.env, timeout_s=None)
        inst.processes[pid] = _Process(pid=pid, spec=proc)
        inst.main_pid = pid

    async def state(self, handle: InstanceHandle) -> MainState:
        fault = await self._call("state", handle.iid)
        if fault is not None:
            raise fault.error
        inst = self._require(handle.iid)
        if inst.spec.main is None:
            return MainState("running")
        if inst.main_pid is None:
            return MainState("created")
        proc = inst.processes.get(inst.main_pid)
        if proc is None:
            return MainState("gone", reason="process record lost")
        if proc.running:
            return MainState("running")
        return MainState("exited", proc.exit_code, proc.error)

    async def logs(self, handle: InstanceHandle, *, nbytes: int) -> bytes:
        inst = self._require(handle.iid)
        proc = None if inst.main_pid is None else inst.processes.get(inst.main_pid)
        return b"" if proc is None or nbytes <= 0 else proc.logs[-nbytes:]

    async def stop(self, handle: InstanceHandle) -> None:
        fault = await self._call("stop", handle.iid)
        if fault is not None:
            raise fault.error
        inst = self._require(handle.iid)
        proc = None if inst.main_pid is None else inst.processes.get(inst.main_pid)
        if proc is not None and proc.running:
            self.finish_process(handle.iid, proc.pid, -15)

    def main_pid(self, iid: str) -> str | None:
        """The process ID of the instance's main process, once started."""
        return self._instances[iid].main_pid

    async def stop_process(self, handle: InstanceHandle, pid: str, *, timeout: float) -> None:
        fault = await self._call("stop_process", handle.iid)
        if fault is not None:
            raise fault.error
        state = await self.status(handle, pid)
        if not state.found:
            raise ExecOutcomeUnknown(f"process {pid} not found", command_id=pid)
        if state.running:
            self.finish_process(handle.iid, pid, -1)

    async def status(self, handle: InstanceHandle, pid: str) -> ProcessStatus:
        fault = await self._call("status", handle.iid)
        if fault is not None:
            raise fault.error
        inst = self._require(handle.iid)
        proc = inst.processes.get(pid)
        if proc is None:
            return ProcessStatus(found=False, running=False, exit_code=None)
        return ProcessStatus(found=True, running=proc.running, exit_code=proc.exit_code, error=proc.error)

    async def output(self, handle: InstanceHandle, pid: str, *, nbytes: int) -> bytes:
        fault = await self._call("output", handle.iid)
        if fault is not None:
            raise fault.error
        inst = self._require(handle.iid)
        proc = inst.processes.get(pid)
        if proc is None:
            raise FlotillaError(
                f"process {pid} not found",
                category=ErrorCategory.NOT_FOUND,
                retryable=False,
            )
        return proc.logs[-nbytes:] if nbytes > 0 else b""

    def files(self, handle: InstanceHandle) -> FileRoot:
        """The instance's filesystem, natively in memory (`FakeRoot`)."""
        return FakeRoot(self, handle)

    def paths(self, iid: str) -> tuple[set[str], set[str]]:
        """The instance's own files and directories by absolute path, shared storage excluded (no call recorded)."""
        inst = self._instances[iid]
        return set(inst.files), set(inst.dirs)

    async def make_dir(self, handle: InstanceHandle, path: str, *, mode: int, uid: int, gid: int) -> None:
        """`mkdir -p` for `uid:gid`: on the instance's own filesystem (directories are recorded, not their owner or
        mode), or on shared storage when one of its volumes covers `path` (`SharedTree.make_dir`)."""
        fault = await self._call("make_dir", handle.iid)
        if fault is not None:
            raise fault.error
        inst = self._require(handle.iid)
        shared = self._shared(handle.iid, path)
        if shared is not None:
            key, read_only = shared
            if read_only:
                raise _read_only()
            assert self.shared_tree is not None
            self.shared_tree.make_dir(key, mode, uid, gid)
            return
        self._local_tmpfs(inst, path)
        parts = posixpath.normpath(path).split("/")
        inst.dirs.update("/".join(parts[:i]) or "/" for i in range(2, len(parts) + 1))

    async def write_file(
        self,
        handle: InstanceHandle,
        path: str,
        data: bytes,
        *,
        mode: int,
        uid: int,
        gid: int,
    ) -> None:
        fault = await self._call("write_file", handle.iid)
        if fault is not None:
            raise fault.error
        inst = self._require(handle.iid)
        shared = self._shared(handle.iid, path)
        if shared is not None:
            key, read_only = shared
            if read_only:
                raise _read_only()
            tree = self.shared_tree
            assert tree is not None
            self.tree_contents[key] = data
            tree.files.add(key)
            tree.modes[key] = f"{mode:04o}"
            tree.owners[key] = f"{uid}:{gid}"
            return
        tmpfs = self._local_tmpfs(inst, path)
        if tmpfs is not None and tmpfs.size_bytes is not None:
            used = sum(len(b) for p, b in inst.files.items() if p != path and p.startswith(tmpfs.mount_path + "/"))
            if used + len(data) > tmpfs.size_bytes:
                raise FlotillaError("no space left on device", category=ErrorCategory.INVALID, retryable=False)
        inst.files[path] = data

    async def read_file(self, handle: InstanceHandle, path: str) -> bytes:
        fault = await self._call("read_file", handle.iid)
        if fault is not None:
            raise fault.error
        self._require(handle.iid)
        data = self.file(handle.iid, path)
        if data is None:
            raise FlotillaError(
                f"no such file: {path}",
                category=ErrorCategory.INVALID,
                retryable=False,
            )
        return data

    async def connect(self, members: Mapping[str, InstanceHandle], topology: Topology) -> None:
        self.connect_calls.append((dict(members), topology))
        fault = await self._call("connect")
        if fault is not None:
            raise fault.error
        for handle in members.values():
            self._require(handle.iid).topology = topology

    async def set_egress(self, handle: InstanceHandle, policy: ExternalPolicy) -> None:
        fault = await self._call("set_egress", handle.iid)
        if fault is not None:
            raise fault.error
        self._require(handle.iid).egress = policy


class FakeRoot:
    """An instance's filesystem as a `FileRoot`, in memory: writes go through the platform's `make_dir` and
    `write_file` (so their faults and call counts apply), reads through `read_file`; `stat`, `list`, `remove` and
    `get_tree` look at the modelled tree (`FakePlatform.paths`, `FakePlatform.file`, the `SharedTree`). The model
    keeps no owner or mode for an instance's own files: they read back as root, 0644 for files and 0755 for
    directories.
    """

    def __init__(self, platform: FakePlatform, handle: InstanceHandle) -> None:
        self._platform = platform
        self._handle = handle

    @staticmethod
    def _path(key: str) -> str:
        return posixpath.join("/", *key_parts(key))

    def _tree(self, path: str) -> tuple[set[str], set[str], SharedTree | None, str]:
        """Files and directories under the tree `path` is on, by that tree's own paths, and `path` in it."""
        iid = self._handle.iid
        shared = self._platform._shared(iid, path)
        if shared is None:
            files, dirs = self._platform.paths(iid)
            return files, dirs, None, path
        tree = self._platform.shared_tree
        assert tree is not None
        return set(tree.files), set(tree.dirs), tree, shared[0]

    async def stat(self, key: str, *, follow: bool = False) -> FileStat | None:
        path = self._path(key)
        files, dirs, tree, at = self._tree(path)
        below = at.rstrip("/") + "/"
        if at in files or self._platform.file(self._handle.iid, path) is not None:
            kind: FileKind = "file"
        elif at in dirs or at in ("/", "") or any(p.startswith(below) for p in files | dirs):
            kind = "dir"
        else:
            return None
        mode, owner = (0o644 if kind == "file" else 0o755), "0:0"
        if tree is not None:
            mode, owner = int(tree.modes.get(at, f"{mode:o}"), 8), tree.owners.get(at, owner)
        uid, gid = owner.split(":")
        data = self._platform.file(self._handle.iid, path) if kind == "file" else None
        return FileStat(mode, int(uid), int(gid), len(data or b""), kind)

    async def mkdir(self, key: str, *, mode: int = 0o755, uid: int | None = None, gid: int | None = None) -> None:
        await self._platform.make_dir(self._handle, self._path(key), mode=mode, uid=uid or 0, gid=gid or 0)

    async def write(self, key: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        limit = self._platform.caps.max_transfer_bytes
        if limit is not None and len(data) > limit:
            raise ValueError("file exceeds transfer limit")
        await self._platform.write_file(self._handle, self._path(key), data, mode=mode, uid=uid, gid=gid)

    async def read(self, key: str) -> bytes:
        data = await self._platform.read_file(self._handle, self._path(key))
        limit = self._platform.caps.max_transfer_bytes
        if limit is not None and len(data) > limit:
            raise ValueError("file exceeds transfer limit")
        return data

    async def put_tree(self, source: Path | None, key: str, *, uid: int, gid: int, readable: bool = False) -> None:
        target = self._path(key)
        if source is None:
            await self._platform.make_dir(self._handle, target, mode=0o755, uid=uid, gid=gid)
            return
        for entry in scan_tree(source, self._platform.caps.max_transfer_bytes):
            mode = readable_mode(entry.mode, entry.is_dir) if readable else entry.mode
            path = posixpath.join(target, *entry.parts)
            if entry.is_dir:
                await self._platform.make_dir(self._handle, path, mode=mode, uid=uid, gid=gid)
                continue
            if not entry.parts:
                parent = posixpath.dirname(target)
                await self._platform.make_dir(self._handle, parent, mode=0o755, uid=uid, gid=gid)
            data = source.joinpath(*entry.parts).read_bytes()
            await self._platform.write_file(self._handle, path, data, mode=mode, uid=uid, gid=gid)

    async def get_tree(
        self, key: str, target: Path, *, exclude: Sequence[str] = (), scratch_dir: str = "/tmp"
    ) -> list[str]:
        path = self._path(key)
        found = await self.stat(key, follow=True)
        if found is None or found.kind != "dir":
            raise FlotillaError(f"no such directory: {path}", category=ErrorCategory.INVALID, retryable=False)
        files, dirs, _, at = self._tree(path)
        prefix = at.rstrip("/") + "/"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name in sorted(p for p in dirs if p.startswith(prefix)):
                if not excluded(name[len(prefix) :], exclude):
                    entry = tarfile.TarInfo(name[len(prefix) :])
                    entry.type, entry.mode = tarfile.DIRTYPE, 0o755
                    archive.addfile(entry)
            for name in sorted(p for p in files if p.startswith(prefix)):
                relative = name[len(prefix) :]
                if excluded(relative, exclude):
                    continue
                payload = self._platform.file(self._handle.iid, path.rstrip("/") + "/" + relative) or b""
                info = tarfile.TarInfo(relative)
                info.mode, info.size = 0o644, len(payload)
                archive.addfile(info, io.BytesIO(payload))
        return unpack_dir(buffer.getvalue(), target, self._platform.caps.max_transfer_bytes)

    async def remove(self, key: str) -> None:
        if not key:
            raise ValueError("refusing to remove the root itself")
        path = self._path(key)
        inst = self._platform._require(self._handle.iid)
        below = path + "/"
        for name in [p for p in inst.files if p == path or p.startswith(below)]:
            del inst.files[name]
        inst.dirs -= {p for p in inst.dirs if p == path or p.startswith(below)}

    async def list(self, key: str) -> list[str]:
        path = self._path(key)
        files, dirs, _, at = self._tree(path)
        prefix = at.rstrip("/") + "/"
        return sorted({p[len(prefix) :].split("/")[0] for p in files | dirs if p.startswith(prefix)})


class SharedTree:
    """In-memory model of shared storage, seen by every instance through the volumes it was created with.

    Storage is one set of keys (relative to the work root; `@<name>/...` on a read-only input root, see
    `input_key`). An instance reaches a key only through a `SharedVolume` in its own `InstanceSpec`: a storage
    sandbox mounts a directory of the work root and each unit its trial volumes, so several units sharing a
    volume read and write the same content, and a path under no mount is that instance's own filesystem.
    `write_file`, `make_dir` and `read_file` on a mounted path go to the tree; a write through a read-only
    mount fails as the kernel would.
    Each create mounts its volumes' directories into existence (`mount_dirs`), as the platform does.

    Commands are the busybox applets the runtime actually issues -- a storage sandbox's `mkdir` / `rm` / `ls` (including
    `ls -d` for existence) / `mv` and `busybox stat` / `busybox tar -xf`, and `chown` / `chmod`, which a unit runs as
    `/.flotilla/bin/busybox <applet>` when it arranges a volume's ownership. A command whose operand is not on shared
    storage goes to the exec handler installed before this tree (by default: unknown commands fail). Once
    installed it becomes the `platform`'s exec handler; `events` records each operation for ordering checks.
    `refuse_ownership` names instances whose root cannot change ownership on storage: their `chown` and `chmod`
    exit non-zero, as a privileged unit's does when it is not the storage owner's peer.

    `mount` and `inputs_mount` are where a storage sandbox mounts the work root and the input roots; they only name the
    defaults, since every path is resolved through the instance's volumes.
    """

    def __init__(
        self, platform: FakePlatform, *, mount: str = "/flotilla-root", inputs_mount: str = "/flotilla-inputs"
    ) -> None:
        self.dirs: set[str] = set()
        self.files: set[str] = set()  # regular files (uploaded task files, copied volume content, staged archives)
        self.owners: dict[str, str] = {}  # path -> "uid:gid"
        self.modes: dict[str, str] = {}  # path -> mode (octal string)
        self.events: list[str] = []
        self.refuse_ownership: set[str] = set()  # iids whose root cannot chown / chmod on storage
        self.mount = mount.rstrip("/") + "/"
        self.inputs_mount = inputs_mount.rstrip("/") + "/"
        self._platform = platform
        self._fallback = platform.exec_handler
        platform.set_exec_handler(self._exec)
        platform.shared_tree = self  # route write_file / read_file to this tree

    @staticmethod
    def input_key(root: str, key: str = "") -> str:
        """Tree path of `key` on the named input root."""
        return f"@{root}/{key}" if key else f"@{root}"

    def mount_dirs(self, volumes: tuple[SharedVolume, ...], declared: bool) -> None:
        """Create the directory each work-root volume mounts, root:root 0755 or, when the create declared
        ownership, owned by the volume's one writer. What exists is left alone."""
        for volume in volumes:
            if volume.root == WORK_ROOT:
                uid, gid = next(iter(volume.writers)) if declared and len(volume.writers) == 1 else (0, 0)
                self.make_dir(volume.key, 0o755, uid, gid)

    def make_dir(self, key: str, mode: int, uid: int, gid: int) -> None:
        """`mkdir -p` done for `uid:gid`: missing parents appear root:root 0755, the directory itself, when
        missing, gets `mode` and `uid:gid`; one that exists is left alone."""
        parts = key.split("/") if key else []
        for depth in range(1, len(parts) + 1):
            path = "/".join(parts[:depth])
            if path not in self.dirs:
                self.dirs.add(path)
                if depth == len(parts):
                    self.owners[path], self.modes[path] = f"{uid}:{gid}", f"{mode:04o}"

    def resolve(self, iid: str, path: str) -> tuple[str, bool] | None:
        """The tree key `path` names on instance `iid`, and whether its mount is read-only; `None` off storage.

        The innermost volume wins, the way a nested mount shadows the one it sits in.
        """
        path = posixpath.normpath(path)
        best: SharedVolume | None = None
        for volume in self._platform.spec_of(iid).mounts:
            mount = volume.mount_path.rstrip("/") or "/"
            if (path == mount or path.startswith(mount.rstrip("/") + "/")) and (
                best is None or len(mount) > len(best.mount_path.rstrip("/"))
            ):
                best = volume
        if best is None:
            return None
        rest = path[len(best.mount_path.rstrip("/")) :].strip("/")
        key = "/".join(part for part in (best.key, rest) if part)
        if best.root != WORK_ROOT:
            key = self.input_key(best.root, key)
        return key, best.read_only

    def _exec(self, iid: str, proc: ProcessSpec) -> ExecResult:
        if proc.argv in (("true",), (_BUSYBOX, "true")):
            return ExecResult(0, b"", b"")
        argv = proc.argv[1:] if proc.argv[0] == _BUSYBOX else proc.argv
        op = argv[0]
        missing = ExecResult(exit_code=1, stdout=b"", stderr=b"No such file or directory")
        read_only = ExecResult(exit_code=1, stdout=b"", stderr=b"Read-only file system")
        if op == "tar" and "-xf" in argv:
            # tar -xf <archive> -C <dir>: unpack a client-packed archive that landed through `write_file`
            archive_path = argv[argv.index("-xf") + 1]
            target = self.resolve(iid, argv[argv.index("-C") + 1])
            if target is None:
                return self._fallback(iid, proc)
            dest, locked = target
            if locked:
                return read_only
            # The archive lands on shared storage (a storage sandbox) or in the unit's own scratch directory (a unit
            # uploading into a mounted volume); either way it is what this instance reads at that path.
            data = self._platform.file(iid, archive_path)
            if data is None or dest not in self.dirs:
                return missing
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
                for member in archive:
                    entry = posixpath.normpath(f"{dest}/{member.name}")
                    if member.isdir():
                        self.dirs.add(entry)
                    else:
                        stream = archive.extractfile(member)
                        assert stream is not None
                        self.files.add(entry)
                        self._platform.tree_contents[entry] = stream.read()
                    self.owners[entry] = f"{member.uid}:{member.gid}"
                    self.modes[entry] = f"{member.mode:04o}"
            source = self.resolve(iid, archive_path)
            self.events.append(f"tar {source[0] if source else archive_path} {dest}")
            return ExecResult(0, b"", b"")
        if op == "mv":  # mv -Tn -- <src> <dest>
            src_end, dest_end = self.resolve(iid, argv[-2]), self.resolve(iid, argv[-1])
            if src_end is None or dest_end is None:
                return self._fallback(iid, proc)
            (src, src_locked), (dest, dest_locked) = src_end, dest_end
            if src_locked or dest_locked:
                return read_only
            if src not in self.dirs and src not in self.files:
                return missing
            if dest in self.dirs or dest in self.files:
                # Real BusyBox 1.36 `-n`: when the target exists it **exits 0 and moves nothing** (verified), rather
                # than failing. The caller detects this via "source still present after the move", so it must be
                # simulated faithfully here, otherwise that check is never reached.
                if _has_short_flag(argv, "n"):
                    return ExecResult(exit_code=0, stdout=b"", stderr=b"")
                return ExecResult(exit_code=1, stdout=b"", stderr=b"File exists")
            self._move(src, dest)
            self.events.append(f"mv {src} {dest}")
            return ExecResult(exit_code=0, stdout=b"", stderr=b"")
        resolved = self.resolve(iid, argv[-1])
        if op not in {"stat", "chmod", "mkdir", "chown", "rm", "ls"} or resolved is None:
            return self._fallback(iid, proc)
        path, locked = resolved
        if locked and op not in ("ls", "stat"):
            return read_only
        if op in ("chown", "chmod") and iid in self.refuse_ownership:
            return ExecResult(exit_code=1, stdout=b"", stderr=f"chown: {path}: Operation not permitted".encode())
        if op == "stat":
            if path not in self.files and path not in self.dirs:
                return missing
            mode = self.modes.get(path, "0755" if path in self.dirs else "0644")
            uid, gid = self.owners.get(path, "0:0").split(":")
            size = len(self._platform.tree_contents.get(path, b""))
            kind = "directory" if path in self.dirs else "regular file"
            return ExecResult(0, f"{mode} {uid} {gid} {size} {kind}\n".encode(), b"")
        if op == "chmod" and argv[1:3] in (("-R", "a+rwX"), ("a+rwX", "--")):
            if path not in self.dirs and path not in self.files:
                return missing
            for entry in {*self.dirs, *self.files} if argv[1] == "-R" else (path,):
                if entry == path or entry.startswith(path + "/"):
                    old = int(self.modes.get(entry, "0755" if entry in self.dirs else "0644"), 8)
                    executable = entry in self.dirs or old & 0o111
                    self.modes[entry] = f"{old | 0o666 | (0o111 if executable else 0):04o}"
            self.events.append(f"open {path}")
        elif op == "chmod":
            if path not in self.dirs and path not in self.files:
                return missing
            self.modes[path] = argv[1]
        elif op == "mkdir":
            parts = path.split("/")
            self.dirs.update("/".join(parts[: i + 1]) for i in range(len(parts)))
            self.events.append(f"mkdir {path}")
        elif op == "chown":
            if path not in self.dirs and path not in self.files:
                return missing
            self.owners[path] = argv[1]
        elif op == "rm":
            self.dirs = {d for d in self.dirs if d != path and not d.startswith(path + "/")}
            self.files = {f for f in self.files if f != path and not f.startswith(path + "/")}
            for records in (self.owners, self.modes, self._platform.tree_contents):
                for key in list(records):
                    if key == path or key.startswith(path + "/"):
                        del records[key]
            self.events.append(f"rm {path}")
        elif op == "ls":
            if _has_short_flag(argv, "d"):
                # ls -d -- <path>: existence check only (real busybox behavior)
                if path not in self.dirs and path not in self.files:
                    return ExecResult(exit_code=1, stdout=b"", stderr=missing.stderr)
                return ExecResult(exit_code=0, stdout=b"", stderr=b"")
            if path not in self.dirs:
                return missing
            entries = {*self.dirs, *self.files}
            children = sorted({e[len(path) + 1 :].split("/")[0] for e in entries if e.startswith(path + "/")})
            return ExecResult(exit_code=0, stdout="".join(f"{c}\n" for c in children).encode(), stderr=b"")
        return ExecResult(exit_code=0, stdout=b"", stderr=b"")

    def _move(self, src: str, dest: str) -> None:
        """Rename `src` (and its subtree) to `dest`, together with owners, modes and file contents."""

        def moved(path: str) -> str:
            return dest + path[len(src) :] if path == src or path.startswith(src + "/") else path

        self.dirs = {moved(d) for d in self.dirs}
        self.files = {moved(f) for f in self.files}
        self.owners = {moved(k): v for k, v in self.owners.items()}
        self.modes = {moved(k): v for k, v in self.modes.items()}
        contents = self._platform.tree_contents
        self._platform.tree_contents = {moved(k): v for k, v in contents.items()}

    def content(self, key: str) -> bytes:
        """Content of an uploaded file (for test assertions)."""
        return self._platform.tree_contents[key]
