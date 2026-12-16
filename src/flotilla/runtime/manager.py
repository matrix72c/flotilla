"""Owned resources. All methods run on the client's background event loop."""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, cast

from opentelemetry import context
from opentelemetry.context import Context
from opentelemetry.trace import Span

from flotilla import _trace
from flotilla.config import PlatformConfig
from flotilla.core import labels, network
from flotilla.core.admission import admission_errors
from flotilla.core.deletion import Deleter
from flotilla.core.reaper import Reaper
from flotilla.core.runtime import Monitor
from flotilla.core.trial import Ready, Trial
from flotilla.core.waiting import Backoff, retrieve, run_all
from flotilla.models.plan import TrialPlan
from flotilla.platform.base import (
    Clock,
    ErrorCategory,
    ExecAttempt,
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    Platform,
    at_stage,
)
from flotilla.platform.clock import SystemClock
from flotilla.runtime.types import (
    CleanupError,
    CleanupReport,
    EnvironmentInfo,
    RunRequest,
    RuntimeEvent,
    ServiceInfo,
    require_timeout,
)

log = logging.getLogger(__name__)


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
    opening: asyncio.Task[EnvironmentInfo] | None = None
    ready: Ready | None = None
    monitor: Monitor | None = None
    released: bool = False
    recovering: dict[str, int] = field(default_factory=dict)  # pending cancellation confirmations per unit
    timer: asyncio.Task[None] | None = None
    operations: set[asyncio.Task[object]] = field(default_factory=set)
    service_operations: dict[asyncio.Task[object], str] = field(default_factory=dict)
    terminations: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    trace: Context | None = None  # the context `open` was called in: the release span's parent, whoever releases


class Manager:
    def __init__(self, cfg: PlatformConfig, *, platform: Platform | None = None, clock: Clock | None = None) -> None:
        self.cfg = cfg
        self.on_event: Callable[[RuntimeEvent], None] | None = None
        self.clock = clock or SystemClock()
        self.platform = platform or cfg.build_platform(clock=self.clock, caps=cfg.platform_capabilities())
        self.launch_id = f"run-{uuid.uuid4().hex[:16]}"
        self.storage = cfg.work_storage(self.platform, self.clock, labels={labels.LAUNCH: self.launch_id})
        self.deleter = Deleter(self.platform, self.clock)
        self.reaper = Reaper(
            self.platform,
            self.clock,
            self.launch_id,
            self.deleter,
            close_timeout_s=cfg.runtime.close_timeout_s,
        )
        self.runs: dict[str, Run] = {}
        self.active = 0
        self.reaping: dict[str, asyncio.Task[None]] = {}
        self.retries: dict[str, asyncio.Task[None]] = {}
        self.failed_runs: dict[str, Run] = {}
        self.cleaned = 0
        self.exec_slots = asyncio.Semaphore(cfg.pacing().exec.concurrency)
        self.cancellations: set[asyncio.Task[None]] = set()
        self.closing = False
        self.started = False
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
        """Mark the manager started. It creates nothing: a client keeps no sandbox of its own, and the launch
        directory appears on shared storage when the platform mounts the launch's first trial volume."""
        self.started = True

    def plan(self, request: RunRequest) -> TrialPlan:
        """Check the caller's plan against this deployment, and return it ready to run.

        The plan arrives built: resolving a task into one is the caller's side of `open`. What is
        left here is what only the deployment knows -- whether its platform can actually honor
        what the plan asks for.
        """
        plan = request.plan
        if set(request.exec_env) - set(plan.units):
            raise invalid("exec_env contains unknown services")
        for error in admission_errors(plan, self.platform.caps):
            raise invalid(error)
        return plan

    async def open(self, eid: str, request: RunRequest, *, startup_s: float | None) -> EnvironmentInfo:
        """Open the group the request's plan describes, within `startup_s` if given.

        The caller decides how many environments to have open at once: there is no queue here, and a platform
        refusing for want of quota is the answer to this open.
        """
        if self.closing or not self.started:
            raise RuntimeError("Flotilla is not accepting environments")
        began = time.monotonic()
        attributes = {"flotilla.environment_id": eid, "flotilla.task": request.plan.task}
        caller = context.get_current()
        self.emit("queued", eid, request=request)
        with _trace.span("sandbox.queue", attributes):
            plan = self.plan(request)
            deadline = time.monotonic() + (request.lifetime or self.cfg.runtime.run_timeout_s)
            run = Run(request, plan, deadline, trace=caller)
            run.opening = asyncio.current_task()
            self.runs[eid] = run
            self.active += 1
            self.reaper.track(eid)
        try:
            with _trace.span("sandbox.open", attributes) as opening:
                self.emit("admitted", eid, elapsed_s=time.monotonic() - began)
                return await self._open(eid, run, startup_s, opening)
        except BaseException as exc:
            self.emit(
                "open_failed",
                eid,
                request=request,
                elapsed_s=time.monotonic() - began,
                category=_trace.category(exc),
            )
            await self.release(eid)
            raise
        finally:
            if eid in self.runs:
                self.runs[eid].opening = None

    async def _open(self, eid: str, run: Run, startup_s: float | None, opening: Span) -> EnvironmentInfo:
        """Create and start the run's trial within `startup_s`, then start its monitor and expiry timer."""
        plan = run.plan
        async with asyncio.timeout(startup_s):
            settings = self.cfg.trial_settings()
            if startup_s is not None:
                # Startup is not renewed: an instance must outlive the whole open budget, then the monitor renews.
                startup_ttl = math.ceil(startup_s + self.cfg.reaper.renew_before_s)
                settings = replace(settings, ttl_s=max(settings.ttl_s, startup_ttl))
            trial = Trial(
                self.platform, self.clock, self.launch_id, self.reaper, plan, eid, settings, storage=self.storage
            )
            try:
                run.ready = await trial.start()
            finally:
                for stage, elapsed in trial.timings.items():
                    self.emit(stage, eid, elapsed_s=elapsed)
                opening.set_attribute("flotilla.recreated", sorted(trial.recreated))
            run.monitor = Monitor(
                self.platform,
                self.clock,
                plan,
                run.ready.handles,
                self.cfg.monitor_settings(),
            )
            run.monitor.start()
            run.timer = asyncio.create_task(self._expire(eid, run.deadline))
            return self.info(eid)

    async def _expire(self, eid: str, deadline: float) -> None:
        await asyncio.sleep(max(0, deadline - time.monotonic()))
        await self.release(eid)

    def get(self, eid: str, service: str | None = None) -> Run:
        """The run behind `eid` for an operation of `service`; `None` is an operation of the whole environment.

        A unit takes no further operation while a cancelled command's stop is being confirmed there:
        the proof holds only if nothing new starts in that unit. The other units keep serving.
        """
        run = self.runs.get(eid)
        if run is None or run.released:
            raise released()
        if run.recovering and (service is None or service in run.recovering):
            raise FlotillaError(
                "command cancellation is being confirmed",
                stage="run",
                category=ErrorCategory.TRANSIENT,
                retryable=False,
            )
        if time.monotonic() >= run.deadline:
            # The expiry timer is about to release the environment.
            raise released()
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
            run.plan.agent_or_none,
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
        run = self.get(eid, service)
        if service not in run.plan.units:
            raise KeyError(service)
        if service in run.terminations:
            raise terminated(service)

        async def execute() -> T:
            began = time.monotonic()
            operation_id = uuid.uuid4().hex
            self.emit("operation_started", eid, service=service, attempt_id=operation_id)
            try:
                self.get(eid, service)
                return await action(run)
            except FlotillaError as exc:
                at_stage(exc, "run")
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
        run = self.get(eid, service)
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
                        try:  # as `docker compose down`: stop the main process, then delete
                            await self.platform.stop(handle)
                        except FlotillaError as exc:
                            log.warning("%s: main process stop failed, deleting anyway: %s", service, exc)
                        if not await self.deleter.delete(handle.iid):
                            raise TimeoutError("service deletion could not be confirmed")
                    self.emit("service_terminated", eid, service=service)
                except BaseException as exc:
                    if isinstance(exc, FlotillaError):
                        at_stage(exc, "run")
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
        unit = (
            None
            if run.ready is None
            else next((name for name, unit in run.ready.handles.items() if unit.iid == handle.iid), None)
        )
        if unit is not None:
            run.recovering[unit] = run.recovering.get(unit, 0) + 1
        self.emit("cancel_requested", eid, command_id=attempt.command_id)

        async def confirm() -> None:
            with _trace.span("sandbox.cancel", {"flotilla.environment_id": eid, "flotilla.service": unit}) as cancel:
                try:
                    async with asyncio.timeout(self.cfg.runtime.cancel_confirm_timeout_s):
                        if attempt.command_id is None:
                            await self.release(eid, preserve_operation=operation)
                            return
                        try:
                            await self.platform.stop_process(
                                handle, attempt.command_id, timeout=self.cfg.runtime.cancel_confirm_timeout_s
                            )
                            stopped = True
                        except FlotillaError:
                            stopped = False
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
                    if unit is not None:
                        run.recovering[unit] -= 1
                        if not run.recovering[unit]:
                            del run.recovering[unit]
                    outcome = "released" if run.released else "confirmed"
                    cancel.set_attribute("flotilla.outcome", outcome)
                    self.emit("cancel_finished", eid, category=outcome, command_id=attempt.command_id)

        task = asyncio.create_task(confirm())
        self.cancellations.add(task)
        task.add_done_callback(self.cancellations.discard)
        await asyncio.shield(task)

    async def set_egress(self, eid: str, policy: ExternalPolicy) -> None:
        """Give every unit its egress under this phase's policy, keeping its peers."""
        run = self.get(eid)
        ready = cast(Ready, run.ready)
        await run_all(
            self.platform.set_egress(ready.handles[name], network.egress(run.plan, name, policy))
            for name in sorted(run.plan.units)
        )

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

    async def _finish_release(self, eid: str, run: Run) -> None:
        attributes = {"flotilla.environment_id": eid, "flotilla.task": run.plan.task}
        with _trace.span("sandbox.release", attributes, parent=run.trace) as releasing:
            await self._confirm_release(eid, run, releasing)

    async def _confirm_release(self, eid: str, run: Run, releasing: Span) -> None:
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
        outcome = "clean" if record.clean else "incomplete"
        releasing.set_attribute("flotilla.outcome", outcome)
        self.emit("cleanup_finished", eid, elapsed_s=time.monotonic() - began, category=outcome)
        self.runs.pop(eid, None)
        self.reaping.pop(eid, None)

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
        for eid in tuple(self.runs):
            await self.release(eid)
        uncertain = False
        try:
            async with asyncio.timeout(timeout):
                await self.drain(timeout)
                # A release may have left instances whose deletion was not confirmed.
                # Retry retained ownership once before closing the reaper, within
                # the same close deadline. Persistent failures remain in the report.
                for eid in tuple(self.failed_runs):
                    if eid not in self.reaping:
                        self._start_retry(eid)
                await self.drain(timeout)
                # The launch directory stays on shared storage; `flotilla gc` collects it once no unit is left.
                if not await self.reaper.close():
                    uncertain = True
        except TimeoutError:
            uncertain = True
        finally:
            for task in tuple(self.reaping.values()):
                task.cancel()
            if self.reaping:
                await asyncio.gather(*tuple(self.reaping.values()), return_exceptions=True)
            for task in tuple(self.cancellations):
                task.cancel()
            if self.cancellations:
                await asyncio.gather(*tuple(self.cancellations), return_exceptions=True)
            await self._close_platform()
        self.close_report = replace(self.report(), uncertain=uncertain)
        return self.close_report

    async def _close_platform(self) -> None:
        try:
            await asyncio.wait_for(self.platform.aclose(), timeout=5)
        except Exception as exc:
            # Connection closure must not replace the resource cleanup report.
            logging.getLogger(__name__).warning("platform connection close failed (%s)", type(exc).__name__)
