"""Owned resources. All methods run on the client's background event loop."""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from flotilla.config import PlatformConfig
from flotilla.core import labels
from flotilla.core.admission import admission_errors
from flotilla.core.anchor import Anchor
from flotilla.core.deletion import Deleter
from flotilla.core.reaper import Reaper
from flotilla.core.runtime import Monitor
from flotilla.core.trial import Ready, Trial
from flotilla.core.waiting import Backoff, RateLimiter, retrieve
from flotilla.models.plan import TrialPlan
from flotilla.platform.base import (
    Clock,
    ErrorCategory,
    ExecAttempt,
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    Platform,
)
from flotilla.platform.clock import SystemClock
from flotilla.platform.execution import confirm_stopped
from flotilla.runtime.types import (
    ENVIRONMENT_RESERVATION_COPIES,
    AdmissionTimeout,
    CleanupError,
    CleanupReport,
    EnvironmentInfo,
    RunRequest,
    RuntimeEvent,
    ServiceInfo,
    require_timeout,
)
from flotilla.runtime.workspace import WorkspaceStore
from flotilla.share.release import ReleaseError, check_release, ensure_builtin_release


def invalid(message: str) -> FlotillaError:
    return FlotillaError(message, stage="prepare", category=ErrorCategory.INVALID, retryable=False)


def released() -> FlotillaError:
    return FlotillaError("environment released or expired", stage="run", category=ErrorCategory.LOST, retryable=True)


def terminated(service: str) -> FlotillaError:
    return FlotillaError(
        "service has been terminated",
        stage="run",
        category=ErrorCategory.INVALID,
        retryable=False,
        service=service,
    )


@dataclass
class Run:
    request: RunRequest
    plan: TrialPlan
    deadline: float
    reservation: int
    reservation_returned: bool = False
    opening: asyncio.Task[EnvironmentInfo] | None = None
    ready: Ready | None = None
    monitor: Monitor | None = None
    released: bool = False
    recovering: int = 0
    timer: asyncio.Task[None] | None = None
    operations: set[asyncio.Task[object]] = field(default_factory=set)
    service_operations: dict[asyncio.Task[object], str] = field(default_factory=dict)
    terminations: dict[str, asyncio.Task[None]] = field(default_factory=dict)


class Manager:
    def __init__(self, cfg: PlatformConfig, *, platform: Platform | None = None, clock: Clock | None = None) -> None:
        self.cfg = cfg
        self.on_event: Callable[[RuntimeEvent], None] | None = None
        self.clock = clock or SystemClock()
        command_rate = RateLimiter(self.clock, cfg.limits.exec_rate)
        self.platform = platform or cfg.build_platform(
            clock=self.clock, caps=cfg.platform_capabilities(), command_gate=command_rate.acquire
        )
        self.launch_id = f"run-{uuid.uuid4().hex[:16]}"
        self.anchor = Anchor(self.platform, self.clock, self.launch_id, cfg.anchor_settings(workspace=True))
        self.workspaces = WorkspaceStore(self.anchor, cfg)
        self.deleter = Deleter(self.platform, self.clock, concurrency=cfg.limits.reap_concurrency)
        self.reaper = Reaper(self.platform, self.clock, self.anchor, self.deleter, cfg.reaper_settings())
        self.runs: dict[str, Run] = {}
        self.active = 0
        self.reaping: dict[str, asyncio.Task[None]] = {}
        self.retries: dict[str, asyncio.Task[None]] = {}
        self.failed_runs: dict[str, Run] = {}
        self.cleaned = 0
        self.reserved = 1  # anchor; each task reserves two instances per service for the startup retry
        self.changed = asyncio.Condition()
        self.exec_slots = asyncio.Semaphore(cfg.limits.exec_concurrency)
        self.cancellations: set[asyncio.Task[None]] = set()
        self.closing = False
        self.started = False
        self.launch_directory_attempted = False
        self.close_report: CleanupReport | None = None
        self.closing_task: asyncio.Task[CleanupReport] | None = None

    def emit(
        self,
        kind: str,
        eid: str,
        *,
        request: RunRequest | None = None,
        elapsed_s: float = 0,
        service: str | None = None,
        category: str | None = None,
        attempt_id: str | None = None,
        command_id: str | None = None,
    ) -> None:
        run = self.runs.get(eid)
        req = request or (run.request if run else None)
        if self.on_event is None or req is None:
            return
        self.on_event(
            RuntimeEvent(kind, eid, req.request_id, req.plan.task, elapsed_s, service, category, attempt_id, command_id)
        )

    async def start(self) -> None:
        # The client owns shutdown even when preparation fails or is cancelled.
        await self.anchor.start()
        if not await self.anchor.exists("", stage="prepare"):
            raise invalid("shared storage root does not exist")
        for name in sorted(self.cfg.inputs):
            if not await self.anchor.exists("", stage="prepare", root=name):
                raise invalid(f"input storage root {name!r} does not exist")
        try:
            if self.cfg.share.builtin:
                await ensure_builtin_release(self.anchor)
            await check_release(self.anchor, self.cfg.share.release, expected_sha256=self.cfg.share.release_sha256)
        except ReleaseError as exc:
            raise invalid(f"pinned share release failed its startup check: {exc}") from exc
        self.launch_directory_attempted = True
        await self.anchor.mkdir(f"launches/{self.launch_id}", stage="prepare")
        self.started = True

    def plan(self, request: RunRequest) -> TrialPlan:
        """Check the caller's plan against this deployment, and return it ready to run.

        The plan arrives built: resolving a task into one is the caller's side of `open`. What is
        left here is what only the deployment knows -- whether its platform can actually honor
        what the plan asks for.
        """
        plan = request.plan
        owned = None if request.workspace_id is None else self.workspaces.owned(request.workspace_id).info.key
        if plan.workspace_root is not None and plan.workspace_root != owned:
            raise invalid("the plan's workspace root is not the workspace this attempt owns")
        if set(request.exec_env) - set(plan.units):
            raise invalid("exec_env contains unknown services")
        for error in admission_errors(plan, self.platform.caps, disable_internet=request.disable_internet):
            raise invalid(error)
        return plan

    async def open(self, eid: str, request: RunRequest, *, admission_s: float, startup_s: float) -> EnvironmentInfo:
        """Wait up to `admission_s` for a slot, then up to `startup_s` from admission until ready."""
        if self.closing or not self.started:
            raise RuntimeError("Flotilla is not accepting environments")
        queued = time.monotonic()
        self.emit("queued", eid, request=request)
        plan = self.plan(request)
        reservation = len(plan.units) * ENVIRONMENT_RESERVATION_COPIES
        if reservation + 1 > self.cfg.limits.instance_budget:
            raise invalid("task exceeds instance_budget (includes startup retry reservations and anchor)")
        limits = self.cfg.limits
        try:
            try:
                async with asyncio.timeout(admission_s):
                    async with self.changed:
                        await self.changed.wait_for(
                            lambda: (
                                self.closing
                                or (
                                    self.active < limits.trial_concurrency
                                    and self.reserved + reservation <= limits.instance_budget
                                )
                            )
                        )
                        if self.closing:
                            raise RuntimeError("Flotilla is closing")
                        self.anchor.ensure_alive("create")
                        if request.workspace_id is not None:
                            self.workspaces.owned(request.workspace_id)
                        # The startup budget starts at admission: queueing never consumes it.
                        run = Run(request, plan, time.monotonic() + startup_s, reservation)
                        run.opening = asyncio.current_task()
                        self.runs[eid] = run
                        self.active += 1
                        self.reserved += reservation
                        self.reaper.track(eid)
            except TimeoutError:
                if eid in self.runs:
                    raise
                raise AdmissionTimeout(
                    f"no admission slot within {admission_s:g}s: active={self.active}/{limits.trial_concurrency}, "
                    f"reserved={self.reserved}+{reservation}/{limits.instance_budget}"
                ) from None
            self.emit("admitted", eid, elapsed_s=time.monotonic() - queued)
            async with asyncio.timeout(startup_s):
                settings = self.cfg.trial_settings()
                # Startup is not renewed: an instance must outlive the whole startup budget, then the monitor renews.
                startup_ttl = math.ceil(startup_s + self.cfg.reaper.renew_before_s)
                settings = replace(settings, ttl_s=max(settings.ttl_s, startup_ttl))
                if request.disable_internet:
                    settings = replace(settings, external=ExternalPolicy(mode="none"))
                trial = Trial(self.platform, self.clock, self.anchor, self.reaper, plan, eid, settings)
                try:
                    run.ready = await trial.start()
                finally:
                    for stage, elapsed in trial.timings.items():
                        self.emit(stage, eid, elapsed_s=elapsed)
                if request.lifetime is not None:
                    run.deadline = time.monotonic() + request.lifetime
                run.monitor = Monitor(
                    self.platform,
                    self.clock,
                    self.anchor,
                    plan,
                    run.ready.handles,
                    run.ready.pids,
                    self.cfg.monitor_settings(),
                )
                run.monitor.start()
                run.timer = asyncio.create_task(self._expire(eid, run.deadline))
                return self.info(eid)
        except BaseException as exc:
            self.emit(
                "open_failed",
                eid,
                request=request,
                elapsed_s=time.monotonic() - queued,
                category=exc.category.value if isinstance(exc, FlotillaError) else type(exc).__name__,
            )
            await self.release(eid)
            raise
        finally:
            if eid in self.runs:
                self.runs[eid].opening = None

    async def _expire(self, eid: str, deadline: float) -> None:
        await asyncio.sleep(max(0, deadline - time.monotonic()))
        await self.release(eid)

    def get(self, eid: str) -> Run:
        run = self.runs.get(eid)
        if run is None or run.released:
            raise released()
        if run.recovering:
            raise FlotillaError(
                "command cancellation is being confirmed",
                stage="run",
                category=ErrorCategory.TRANSIENT,
                retryable=False,
            )
        if time.monotonic() >= run.deadline:
            # The expiry timer is about to release the environment.
            raise released()
        self.anchor.ensure_alive("run")
        if run.monitor and run.monitor.lost:
            raise run.monitor.lost
        return run

    def info(self, eid: str) -> EnvironmentInfo:
        run = self.runs[eid]
        assert run.ready is not None
        return EnvironmentInfo(
            eid,
            run.request.request_id,
            run.plan.task,
            run.plan.agent,
            tuple(
                ServiceInfo(
                    name,
                    handle.iid,
                    run.plan.units[name].image,
                    run.plan.units[name].context.cwd,
                    run.plan.units[name].resources.cpu,
                    run.plan.units[name].resources.memory,
                )
                for name, handle in sorted(run.ready.handles.items())
            ),
            tuple(run.ready.timings.items()),
            "released" if run.released else "ready",
            tuple(sorted(self.cfg.security.accept_insecure)),
        )

    async def operation[T](
        self,
        eid: str,
        service: str,
        action: Callable[[Run], Awaitable[T]],
        interrupted: Callable[[], FlotillaError] | None = None,
    ) -> T:
        """Run `action` as a tracked operation of `service`.

        Release and terminate cancel the operation's own task; the caller then gets
        `interrupted()` instead of the `CancelledError` that only its own cancellation raises.
        """
        run = self.get(eid)
        if service not in run.plan.units:
            raise KeyError(service)
        if service in run.terminations:
            raise terminated(service)

        async def execute() -> T:
            began = time.monotonic()
            operation_id = uuid.uuid4().hex
            self.emit("operation_started", eid, service=service, attempt_id=operation_id)
            try:
                self.get(eid)
                return await action(run)
            except FlotillaError as exc:
                if exc.category is ErrorCategory.NOT_FOUND and run.monitor:
                    lost = await run.monitor.confirm(service)
                    if lost:
                        raise lost from exc
                raise
            finally:
                self.emit(
                    "operation_finished",
                    eid,
                    service=service,
                    elapsed_s=time.monotonic() - began,
                    attempt_id=operation_id,
                )

        task = asyncio.create_task(execute())
        run.operations.add(task)
        run.service_operations[task] = service
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            if interrupted is not None:
                raise interrupted() from None
            if run.released:
                raise released() from None
            raise terminated(service) from None
        finally:
            run.operations.discard(task)
            run.service_operations.pop(task, None)

    async def terminate(self, eid: str, service: str, timeout: float) -> None:
        """Permanently terminate a single owned sandbox, confirming deletion."""
        require_timeout(timeout)
        run = self.get(eid)
        if service not in run.plan.units:
            raise KeyError(service)
        if service not in run.terminations:
            assert run.monitor is not None and run.ready is not None
            run.monitor.retire(service)

            async def finish() -> None:
                assert run.ready is not None and run.monitor is not None
                handle = run.ready.handles[service]
                operations = [task for task, name in run.service_operations.items() if name == service]
                try:
                    async with asyncio.timeout(timeout):
                        for task in operations:
                            task.cancel()
                        if operations:
                            await asyncio.gather(*operations, return_exceptions=True)
                        if not await self.deleter.delete(handle.iid):
                            raise TimeoutError("service deletion could not be confirmed")
                    self.emit("service_terminated", eid, service=service)
                except BaseException as exc:
                    run.monitor.mark_lost(f"termination of service {service} was not confirmed", cause=exc)
                    if isinstance(exc, TimeoutError):
                        raise TimeoutError(
                            f"termination not confirmed: environment={eid}, service={service}, "
                            f"instance={handle.iid}, timeout={timeout}s; release the environment to retry cleanup"
                        ) from exc
                    raise

            task = asyncio.create_task(finish())
            task.add_done_callback(retrieve)
            run.terminations[service] = task
        await asyncio.shield(run.terminations[service])

    async def cancel_execution(self, eid: str, handle: InstanceHandle, attempt: ExecAttempt) -> None:
        run = self.runs.get(eid)
        if run is None or not attempt.sent or run.released:
            return
        if run.ready and any(run.ready.handles[name].iid == handle.iid for name in run.terminations):
            # The owned termination task confirms deletion of the whole sandbox.
            return
        operation = asyncio.current_task()
        run.recovering += 1
        self.emit("cancel_requested", eid, command_id=attempt.command_id)

        async def confirm() -> None:
            try:
                async with asyncio.timeout(self.cfg.runtime.cancel_confirm_timeout_s):
                    if attempt.command_id is None:
                        await self.release(eid, preserve_operation=operation)
                        return
                    stopped = await confirm_stopped(
                        self.clock,
                        attempt.command_id,
                        lambda pid: self.platform.interrupt(handle, pid),
                        lambda pid: self.platform.process_status(handle, pid),
                        self.cfg.runtime.cancel_confirm_timeout_s,
                    )
                    if not stopped:
                        await self.release(eid, preserve_operation=operation)
                    # Only a proven-lost unit invalidates the environment; unconfirmed health is left to `check()`.
                    elif (
                        run.monitor
                        and (error := await run.monitor.check()) is not None
                        and error.category is ErrorCategory.LOST
                    ):
                        raise error
            except Exception:
                await self.release(eid, preserve_operation=operation)
            finally:
                run.recovering -= 1
                self.emit(
                    "cancel_finished",
                    eid,
                    category="released" if run.released else "confirmed",
                    command_id=attempt.command_id,
                )

        task = asyncio.create_task(confirm())
        self.cancellations.add(task)
        task.add_done_callback(self.cancellations.discard)
        await asyncio.shield(task)

    async def check(self, eid: str) -> None:
        run = self.get(eid)
        assert run.monitor is not None
        if (error := await run.monitor.check()) is not None:
            raise error
        self.get(eid)

    async def release(self, eid: str, *, preserve_operation: asyncio.Task[Any] | None = None) -> None:
        run = self.runs.get(eid)
        if run is None or run.released:
            return
        # No suspension before ownership transfer: cancellation cannot interrupt this transition.
        run.released = True
        self.active -= 1
        current = asyncio.current_task()
        # Confirmation runs in its own task. Let its initiating operation report
        # the unknown outcome instead of cancelling it as collateral cleanup.
        for task in (run.opening, run.timer, *run.operations):
            if task is not None and task is not current and task is not preserve_operation:
                task.cancel()
        self.reaper.release(eid)
        self.reaping[eid] = asyncio.create_task(self._finish_release(eid, run))
        async with self.changed:
            self.changed.notify_all()

    async def _finish_release(self, eid: str, run: Run) -> None:
        began = time.monotonic()
        if run.monitor:
            await run.monitor.stop()
        if run.operations:
            await asyncio.gather(*tuple(run.operations), return_exceptions=True)
        if run.terminations:
            for task in run.terminations.values():
                task.cancel()
            await asyncio.gather(*run.terminations.values(), return_exceptions=True)
        record = await self.reaper.wait(eid)
        if not record.instances and not record.uncertain and not run.reservation_returned:
            # Directories left behind hold no instance budget: the reservation goes back with the instances.
            run.reservation_returned = True
            self.reserved -= run.reservation
        if record.clean:
            self.reaper.completed.pop(eid)
            self.failed_runs.pop(eid, None)
            self.cleaned += 1
        else:
            # The not-clean record stays in `reaper.completed` (see `reaper.unresolved`); only the run is ours.
            self.failed_runs[eid] = run
            if not self.closing and eid not in self.retries:
                task = asyncio.create_task(self._retry_release(eid, run))
                self.retries[eid] = task
                task.add_done_callback(retrieve)
        self.emit(
            "cleanup_finished",
            eid,
            elapsed_s=time.monotonic() - began,
            category="clean" if record.clean else "incomplete",
        )
        self.runs.pop(eid, None)
        self.reaping.pop(eid, None)
        async with self.changed:
            self.changed.notify_all()

    def _start_retry(self, eid: str) -> asyncio.Task[None]:
        """Retry an incomplete cleanup from its retained ownership record. Never suspends."""
        self.reaper.retry(eid)
        task = asyncio.create_task(self._finish_release(eid, self.failed_runs[eid]))
        self.reaping[eid] = task
        return task

    async def _retry_release(self, eid: str, run: Run) -> None:
        """Retry an incomplete cleanup with backoff until it is clean, the client closes, or another retry takes it."""
        backoff = Backoff(1.0, cap=60.0)
        try:
            while True:
                await self.clock.sleep(backoff.next())
                if self.closing or self.failed_runs.get(eid) is not run:
                    return
                pending = self.reaping.get(eid)
                if pending is None:
                    pending = self._start_retry(eid)
                await asyncio.shield(pending)
        finally:
            self.retries.pop(eid, None)

    async def wait_release(self, eid: str, timeout: float) -> CleanupReport:
        """Wait only for this environment; cancellation never cancels its reaper."""
        require_timeout(timeout)
        if eid in self.failed_runs and eid not in self.reaping and not self.closing:
            self._start_retry(eid)
        await self.release(eid)
        pending = self.reaping.get(eid)
        if pending is not None:
            done, _ = await asyncio.wait({pending}, timeout=timeout)
            if done:
                pending.result()
        report = self.report({eid})
        if not report.clean:
            raise CleanupError(report)
        return report

    def report(self, ids: set[str] | None = None) -> CleanupReport:
        records = dict(self.reaper.unresolved)
        for eid in self.reaping:
            if self.reaper.is_tracking(eid) or eid in self.reaper.completed:
                records[eid] = self.reaper.snapshot(eid)
        return CleanupReport(
            self.launch_id,
            self.cleaned,
            tuple(record for eid, record in sorted(records.items()) if ids is None or eid in ids),
        )

    async def release_workspace(self, wid: str) -> None:
        """Never remove storage still referenced by active or incompletely reaped environments."""
        record = self.workspaces.records.get(wid)
        if record is None:
            return
        record.closing = True
        dependent = {eid for eid, run in {**self.runs, **self.failed_runs}.items() if run.request.workspace_id == wid}
        for eid in dependent:
            await self.wait_release(eid, self.cfg.timeouts.close)
        await self.workspaces.remove(wid)

    async def drain(self, timeout: float) -> CleanupReport:
        require_timeout(timeout)
        ids = set(self.reaping) | set(self.failed_runs)
        tasks = tuple(self.reaping.values())
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
        return self.report(ids)

    async def close(self, timeout: float) -> CleanupReport:
        require_timeout(timeout)
        if self.closing_task is None:
            self.closing_task = asyncio.create_task(self._close(timeout))
        return await asyncio.shield(self.closing_task)

    async def _close(self, timeout: float) -> CleanupReport:
        # Background retries stop here; the retained cleanups below run once more inside the close deadline.
        self.closing = True
        for task in tuple(self.retries.values()):
            task.cancel()
        if self.retries:
            await asyncio.gather(*tuple(self.retries.values()), return_exceptions=True)
        async with self.changed:
            self.changed.notify_all()
        for eid in tuple(self.runs):
            await self.release(eid)
        anchor_id = self.anchor.iid
        launch_dirs: tuple[str, ...] = ()
        anchor_left: tuple[str, ...] = ()
        uncertain = False
        anchor_cleanup = self.deleter.scope()
        try:
            async with asyncio.timeout(timeout):
                await self.workspaces.settle()
                await self.drain(timeout)
                # A release may have failed while NFS handles were still open.
                # Retry retained ownership once before retiring the anchor, within
                # the same close deadline. Persistent failures remain in the report.
                for eid in tuple(self.failed_runs):
                    if eid not in self.reaping:
                        self._start_retry(eid)
                await self.drain(timeout)
                if self.launch_directory_attempted:
                    clean = await self.reaper.close()
                else:
                    await self.anchor.close()
                    clean = True
                # Reaper's close deletes the anchor; confirm independently before claiming clean.
                if anchor_id and not await self.deleter.delete(anchor_id):
                    anchor_left = (anchor_id,)
                if self.anchor.creation_uncertain:
                    # Cancelled create may have taken effect without returning an ID.
                    uncertain = not await anchor_cleanup.sweep(
                        labels.anchor_labels(self.launch_id),
                        until=self.clock.monotonic() + self.platform.caps.list_visibility_s,
                    )
                    anchor_left = tuple(sorted(set(anchor_left) | anchor_cleanup.pending()))
                if not clean:
                    launch_dirs = (f"launches/{self.launch_id}",)
        except TimeoutError:
            launch_dirs = (f"launches/{self.launch_id}",) if self.launch_directory_attempted else ()
            anchor_left = tuple(sorted(({anchor_id} if anchor_id else set()) | anchor_cleanup.pending()))
            uncertain = True
        finally:
            anchor_cleanup.cancel()
            for task in tuple(self.reaping.values()):
                task.cancel()
            if self.reaping:
                await asyncio.gather(*tuple(self.reaping.values()), return_exceptions=True)
            for task in tuple(self.cancellations):
                task.cancel()
            if self.cancellations:
                await asyncio.gather(*tuple(self.cancellations), return_exceptions=True)
            await self._close_platform()
        self.close_report = replace(
            self.report(), launch_directories=launch_dirs, anchor_instances=anchor_left, uncertain=uncertain
        )
        return self.close_report

    async def _close_platform(self) -> None:
        try:
            await asyncio.wait_for(self.platform.aclose(), timeout=5)
        except Exception as exc:
            # Connection closure must not replace the resource cleanup report.
            logging.getLogger(__name__).warning("platform connection close failed (%s)", type(exc).__name__)
