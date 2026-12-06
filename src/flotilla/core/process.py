"""Start and monitor service processes using actual dependency gates."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping

from flotilla.core.waiting import run_all
from flotilla.models.plan import Condition, Healthcheck, TrialPlan, Unit
from flotilla.platform.base import (
    Clock,
    ErrorCategory,
    ExecResult,
    FlotillaError,
    InstanceHandle,
    MainProcess,
    Platform,
    ProcessSpec,
    refused_before_effect,
)

log = logging.getLogger(__name__)

TAIL_BYTES = 4096
_OWN_TIMEOUT_S = 30.0  # the orchestration core's own execs (no-op liveness probes in core/runtime.py)


def service_spec(unit: Unit, argv: tuple[str, ...], *, timeout_s: float | None) -> ProcessSpec:
    """Build a `ProcessSpec` from the service's exec context (main process and healthchecks use its env, user, cwd)."""
    ctx = unit.context
    return ProcessSpec(argv=argv, uid=ctx.uid, gid=ctx.gid, cwd=ctx.cwd, env=ctx.env, timeout_s=timeout_s)


def main_process(unit: Unit) -> MainProcess | None:
    """The unit's main process as its instance is created with it; None for a unit without a command."""
    if unit.command is None:
        return None
    ctx = unit.context
    return MainProcess(
        unit.command, ctx.uid, ctx.gid, ctx.cwd, ctx.env, stop_signal=unit.stop_signal, stop_grace_s=unit.stop_grace_s
    )


def own_spec(argv: tuple[str, ...], *, timeout_s: float = _OWN_TIMEOUT_S) -> ProcessSpec:
    """The orchestration core's own operations: empty env, root, `/`."""
    return ProcessSpec(argv=argv, uid=0, gid=0, cwd="/", env={}, timeout_s=timeout_s)


async def launch(platform: Platform, handle: InstanceHandle, service: str) -> None:
    """Start the unit's main process, the one its spec defines (`InstanceSpec.main`)."""
    try:
        await platform.start(handle)
    except FlotillaError as exc:
        raise _infra(service, exc) from exc


async def tail(platform: Platform, handle: InstanceHandle, nbytes: int = TAIL_BYTES) -> str:
    """Tail of the main process's combined output; empty if unreadable (diagnostics only; never masks the error)."""
    try:
        data = await platform.logs(handle, nbytes=nbytes)
    except FlotillaError:
        return ""
    return data.decode(errors="replace")


async def wait_healthy(
    platform: Platform,
    clock: Clock,
    handle: InstanceHandle,
    service: str,
    unit: Unit,
    *,
    started_at: float,
) -> None:
    """Run healthchecks with Docker semantics until the first healthy result. Raise a `service` error on unhealthy.

    - The first check runs one interval after start; `start_interval` within `start_period`, `interval` after;
    - exit code 0 is healthy; timeout or non-zero is a failure; failures within `start_period` don't count to `retries`;
    - retryable exec channel errors are not check results; that round is skipped;
    - after each check with a result, the process is checked: if it exited, fail immediately. In Docker the container
      exits with its main process, so failures don't wait out retries and success doesn't count (checks like
      `test -f /ready` can still pass after the process exits, while the placeholder entrypoint keeps the sandbox up).
    """
    hc = unit.healthcheck
    assert hc is not None
    failures = 0
    while True:
        await clock.sleep(_interval(hc, clock.monotonic() - started_at))
        in_start_period = clock.monotonic() - started_at < hc.start_period_s
        result = await _probe(platform, handle, service, unit, hc)
        if result is None:
            continue
        exit_code = await _exited(platform, handle, service)
        if exit_code is not None:
            raise await _service_error(
                platform, handle, service, f"process exited during healthcheck (exit code {exit_code})"
            )
        if result.exit_code == 0 and not result.timed_out:
            return
        if not in_start_period:
            failures += 1
        if failures >= hc.retries:
            why = "timeout" if result.timed_out else f"exit code {result.exit_code}"
            raise await _service_error(
                platform, handle, service, f"healthcheck failed {failures} consecutive times (last: {why})"
            )


async def wait_exit(
    platform: Platform,
    clock: Clock,
    handle: InstanceHandle,
    service: str,
    *,
    poll_interval_s: float,
) -> int:
    """Poll the main process's `state` every `poll_interval_s` and return its exit code (exit detection during
    start)."""
    while True:
        exit_code = await _exited(platform, handle, service)
        if exit_code is not None:
            return exit_code
        await clock.sleep(poll_interval_s)


def _interval(hc: Healthcheck, elapsed: float) -> float:
    return hc.start_interval_s if elapsed < hc.start_period_s else hc.interval_s


async def _probe(
    platform: Platform, handle: InstanceHandle, service: str, unit: Unit, hc: Healthcheck
) -> ExecResult | None:
    try:
        return await platform.exec(handle, service_spec(unit, hc.test, timeout_s=hc.timeout_s))
    except FlotillaError as exc:
        if (exc.retryable and exc.category in (ErrorCategory.TRANSIENT, ErrorCategory.RATE_LIMITED)) or (
            refused_before_effect(exc)
        ):
            log.warning("%s: healthcheck exec channel error, skipping this round: %s", service, exc)
            return None
        raise _infra(service, exc) from exc


async def _exited(platform: Platform, handle: InstanceHandle, service: str) -> int | None:
    """Return the exit code if exited, None if running. A main process the platform lost is an infra failure."""
    try:
        state = await platform.state(handle)
    except FlotillaError as exc:
        if exc.category in (ErrorCategory.TRANSIENT, ErrorCategory.RATE_LIMITED):
            return None
        raise _infra(service, exc) from exc
    if state.status == "gone":
        raise FlotillaError(
            f"{service}: main process is gone" + (f" ({state.reason})" if state.reason else ""),
            stage="start",
            category=ErrorCategory.TRANSIENT,
            retryable=True,
            service=service,
        )
    if state.status != "exited":
        return None
    if state.reason:
        # The log tail cannot say why a process that never started or was signalled ended; the platform's reason can.
        log.warning("%s: main process exited: %s", service, state.reason)
    return state.exit_code if state.exit_code is not None else -1


def _infra(service: str, exc: FlotillaError) -> FlotillaError:
    """Platform errors during start: a vanished instance is retryable; others keep their category."""
    if exc.category is ErrorCategory.NOT_FOUND:
        return FlotillaError(
            f"{service}: instance vanished during start: {exc}",
            stage="start",
            category=ErrorCategory.TRANSIENT,
            retryable=True,
            service=service,
        )
    return FlotillaError(str(exc), stage="start", category=exc.category, retryable=exc.retryable, service=service)


async def _service_error(platform: Platform, handle: InstanceHandle, service: str, why: str) -> FlotillaError:
    logs = await tail(platform, handle)
    message = f"{service}: {why}" + (f"\n--- log tail ---\n{logs}" if logs else "")
    return FlotillaError(message, stage="start", category=ErrorCategory.SERVICE, retryable=False, service=service)


async def start_all(
    platform: Platform,
    clock: Clock,
    plan: TrialPlan,
    handles: Mapping[str, InstanceHandle],
    *,
    poll_interval_s: float = 2.0,
) -> None:
    """Start all services gated by depends_on and wait until ready (see module docs). Any failure cancels the rest."""
    await _Runner(platform, clock, plan, handles, poll_interval_s).run()


class _Gate:
    """One-shot result gate: after `open()` or `fail(exc)`, `wait()` returns or raises that exception."""

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._error: FlotillaError | None = None

    def open(self) -> None:
        self._event.set()

    def fail(self, exc: FlotillaError) -> None:
        self._error = exc
        self._event.set()

    async def wait(self) -> None:
        await self._event.wait()
        if self._error is not None:
            raise self._error


class _Runner:
    def __init__(
        self,
        platform: Platform,
        clock: Clock,
        plan: TrialPlan,
        handles: Mapping[str, InstanceHandle],
        poll_interval_s: float,
    ) -> None:
        self._platform = platform
        self._clock = clock
        self._plan = plan
        self._handles = handles
        self._poll = poll_interval_s
        # Three gates per service: started, healthy, exited with 0.
        conditions: tuple[Condition, ...] = ("service_started", "service_healthy", "service_completed_successfully")
        self._gates: dict[tuple[str, Condition], _Gate] = {(u, c): _Gate() for u in plan.units for c in conditions}
        awaited = {(dep, d.condition) for deps in plan.depends_on.values() for dep, d in deps.items()}
        self._wait_exit = {u for u, c in awaited if c == "service_completed_successfully"}
        self._wait_health = {u for u, c in awaited if c == "service_healthy"}

    async def run(self) -> None:
        await run_all(self._service(u) for u in sorted(self._plan.units))

    async def _service(self, name: str) -> None:
        unit = self._plan.units[name]
        if not await self._wait_dependencies(name):
            return  # a required dep failed: its task reports the original error; dependents neither start nor report
        if unit.command is None:  # standalone sandbox driven only by client exec: no main process
            self._gates[(name, "service_started")].open()
            return
        await launch(self._platform, self._handles[name], name)
        started_at = self._clock.monotonic()
        self._gates[(name, "service_started")].open()
        if name in self._wait_exit:
            if name in self._wait_health:
                await run_all((self._health(name, unit, started_at), self._completion(name)))
            else:
                # A one-shot service only needs health when a dependent explicitly requires it.
                await self._completion(name)
        elif unit.healthcheck is not None:
            await self._health(name, unit, started_at)

    async def _wait_dependencies(self, name: str) -> bool:
        """Wait for dependency conditions. False if a required dependency failed (the dependent must not start)."""
        for dep, d in sorted(self._plan.depends_on.get(name, {}).items()):
            if dep not in self._plan.units:
                continue  # validate() ensures required dependencies exist; this can only be an absent optional one
            try:
                await self._gates[(dep, d.condition)].wait()
            except FlotillaError:
                if d.required:
                    return False
                log.info("%s: optional dependency %s did not reach %s, not blocking", name, dep, d.condition)
        return True

    async def _health(self, name: str, unit: Unit, started_at: float) -> None:
        gate = self._gates[(name, "service_healthy")]
        try:
            await wait_healthy(self._platform, self._clock, self._handles[name], name, unit, started_at=started_at)
        except FlotillaError as exc:
            gate.fail(exc)
            raise
        gate.open()

    async def _completion(self, name: str) -> None:
        gate = self._gates[(name, "service_completed_successfully")]
        handle = self._handles[name]
        try:
            code = await wait_exit(self._platform, self._clock, handle, name, poll_interval_s=self._poll)
            if code != 0:
                raise await _service_error(self._platform, handle, name, f"one-shot service exit code {code}")
        except FlotillaError as exc:
            gate.fail(exc)
            raise
        gate.open()


def start_timeout(plan: TrialPlan, *, slack_s: float = 120.0, cap_s: float = 1800.0) -> float:
    """Start stage timeout: the longest sum of healthcheck durations along a dependency chain plus `slack_s`, capped
    at `cap_s`.

    A single healthcheck's maximum duration is estimated as `start_period + (retries + 1) * (interval + timeout)`.
    Readiness requires all healthchecks to pass, so take the longest chain over all services, not just dependencies.
    """
    longest: dict[str, float] = {}

    def chain(name: str) -> float:
        if name not in longest:
            hc = plan.units[name].healthcheck
            own = 0.0 if hc is None else hc.start_period_s + (hc.retries + 1) * (hc.interval_s + hc.timeout_s)
            deps = [d for d in plan.depends_on.get(name, {}) if d in plan.units]
            longest[name] = own + max((chain(d) for d in deps), default=0.0)
        return longest[name]

    return min(cap_s, max(chain(u) for u in plan.units) + slack_s)
