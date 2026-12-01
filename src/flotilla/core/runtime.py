"""Maintain environment health and renewable leases."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from flotilla.core import process
from flotilla.core.anchor import Anchor
from flotilla.core.waiting import Backoff, Expired, describe, run_all, within
from flotilla.models.plan import TrialPlan
from flotilla.platform.base import (
    Clock,
    ErrorCategory,
    ExecAttempt,
    ExecResult,
    FlotillaError,
    InstanceHandle,
    InstanceState,
    InstanceStatus,
    Platform,
    ProcessStatus,
    refused_before_effect,
)
from flotilla.platform.sandbox_root import BUSYBOX

log = logging.getLogger(__name__)

# How long a no-op probe may take before it counts as timed out. execd answers in well under a second even with the
# sandbox's CPUs saturated, so a slow answer still proves the channel; past this, `check()` retries and then reviews
# the verdict with a ping before marking the trial lost.
NOOP_PROBE_TIMEOUT_S = 15.0
# Budget for that review: a ping that does not answer in time counts as not answered.
PING_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class MonitorSettings:
    renew_before_s: float = 1800.0  # renew when remaining TTL drops below this (30 minutes)
    ttl_s: int = 6 * 3600  # renewal sets expiry to now + ttl_s (capped at the deployment max_ttl_seconds)
    check_timeout_s: float = 10.0  # check() timeout
    renew_margin_s: float = 120.0  # on renewal failure retry with backoff; lost once remaining TTL drops below this

    def __post_init__(self) -> None:
        if self.check_timeout_s <= 0:
            raise ValueError("check_timeout_s must be > 0")


@dataclass(frozen=True)
class UnitProbe:
    """One unit's readings in a single check pass. `noop` is present only when the instance is `RUNNING`
    (exec is not attempted otherwise); `process` only when the unit has a main-process pid."""

    state: InstanceState
    noop: ExecResult | None = None
    process: ProcessStatus | None = None


class Monitor:
    """Runtime monitoring of a ready trial (see module docs)."""

    def __init__(
        self,
        platform: Platform,
        clock: Clock,
        anchor: Anchor,
        plan: TrialPlan,
        handles: Mapping[str, InstanceHandle],
        pids: Mapping[str, str],
        settings: MonitorSettings,
    ) -> None:
        self._platform = platform
        self._clock = clock
        self._anchor = anchor
        self._plan = plan
        self._handles = dict(handles)
        self._pids = dict(pids)
        self._settings = settings
        max_ttl = platform.caps.max_ttl_seconds
        self._ttl = min(settings.ttl_s, max_ttl) if max_ttl is not None else settings.ttl_s
        # The deployment TTL cap may be below renew_before_s: renew at most half a TTL early, or renewals would spin.
        self._renew_before = min(settings.renew_before_s, self._ttl / 2)
        self._renew_margin = min(settings.renew_margin_s, self._renew_before / 2)
        self._lost: FlotillaError | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._retired: set[str] = set()

    def retire(self, unit: str) -> None:
        """Stop monitoring a service deliberately terminated by its resource owner: its disappearance must not
        mark the trial `lost`. Checks and renewals drop retired units after their in-flight reads return."""
        if unit not in self._handles:
            raise KeyError(unit)
        self._retired.add(unit)

    @property
    def lost(self) -> FlotillaError | None:
        """The error if the trial is marked `lost`; otherwise None."""
        return self._lost

    def start(self) -> None:
        if self._tasks:
            raise RuntimeError("monitor can only be started once")
        self._tasks.append(asyncio.create_task(self._renew_loop()))
        self._tasks.append(asyncio.create_task(self._watch_launch()))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.wait(self._tasks)

    def mark_lost(self, why: str, *, cause: BaseException | None = None) -> FlotillaError:
        """Mark `lost` (only the first time counts) and return the `lost` error."""
        if self._lost is None:
            log.error("trial marked lost: %s", why)
            err = FlotillaError(why, stage="run", category=ErrorCategory.LOST, retryable=True)
            if cause is not None:
                err.__cause__ = cause
            self._lost = err
        return self._lost

    async def confirm(self, unit: str) -> FlotillaError | None:
        """Confirm a unit right after exec returns `not_found`: mark `lost` if the instance is gone or terminated.
        Return the `lost` error or None."""
        if self._lost is not None:
            return self._lost
        try:
            state = await self._platform.get(self._handles[unit].iid)
        except FlotillaError as exc:
            if unit in self._retired:  # deliberately terminated while this query was in flight: expected, not lost
                return None
            if exc.category is ErrorCategory.NOT_FOUND:
                return self.mark_lost(f"unit {unit} instance no longer exists", cause=exc)
            log.warning("failed to query unit %s, health unknown: %s", unit, exc)
            return None
        if unit not in self._retired and state.status is not InstanceStatus.RUNNING:
            return self.mark_lost(f"unit {unit} status is {describe(state)}")
        return None

    async def check(self) -> FlotillaError | None:
        """Time-bounded health check; never raises. None if healthy, else an error with stage/category/retryable."""
        if self._lost is not None:
            return self._lost
        # Units whose no-op probe the platform took in during this check. Only their failures can mark the
        # trial lost; a budget that passes while every probe still waits in this client's queues proves nothing.
        evidence: set[str] = set()
        try:
            result = await within(self._clock, self._settings.check_timeout_s, self._check_with_retry(evidence))
        except Expired:
            if not evidence:
                return FlotillaError(
                    f"check() could not be scheduled within {self._settings.check_timeout_s}s (client contention)",
                    stage="run",
                    category=ErrorCategory.TRANSIENT,
                    retryable=True,
                )
            why = f"check() could not confirm health within {self._settings.check_timeout_s}s"
            return await self._judge(evidence, why)
        except (
            FlotillaError
        ) as exc:  # the query itself failed: health unconfirmed, judged below (_check returns service errors)
            return await self._judge(evidence, f"check() failed: {exc}", cause=exc)
        return result

    async def _judge(self, evidence: set[str], why: str, *, cause: FlotillaError | None = None) -> FlotillaError:
        """Verdict for a check the command channel could not confirm: `lost` unless every live unit whose probe was
        taken in still answers a maintenance ping, in which case the trial is alive but unconfirmed (retryable).

        A no-op that never answers says the command channel is degraded, not that the daemon is gone; a daemon that
        answers may be slow, so the next check decides. Without evidence no live unit was probed, so the error stands.
        """
        live = sorted(evidence - self._retired)
        if not live:
            return self.mark_lost(why, cause=cause)
        units = ", ".join(live)
        try:
            await within(self._clock, PING_TIMEOUT_S, run_all(self._platform.ping(self._handles[u]) for u in live))
        except (Expired, FlotillaError) as exc:
            return self.mark_lost(f"{why}; execd on {units} did not answer /ready either", cause=cause or exc)
        log.warning("health unconfirmed through the command channel but execd answered /ready on %s: %s", units, why)
        unconfirmed = FlotillaError(
            f"{why}; execd on {units} answered /ready, so it is slow rather than gone",
            stage="run",
            category=ErrorCategory.TRANSIENT,
            retryable=True,
        )
        if cause is not None:
            unconfirmed.__cause__ = cause
        return unconfirmed

    async def _check_with_retry(self, evidence: set[str]) -> FlotillaError | None:
        # These operations only read state or execute `true`; repeating them
        # cannot repeat a user's tool action. The enclosing deadline bounds
        # retries and still fails closed when health cannot be established.
        backoff = Backoff(1.0, cap=4.0)
        while True:
            try:
                return await self._check(evidence)
            except FlotillaError as exc:
                if not exc.retryable or exc.category not in (ErrorCategory.TRANSIENT, ErrorCategory.RATE_LIMITED):
                    raise
                log.warning("transient health probe failure, retrying within check budget: %s", exc)
                await self._clock.sleep(backoff.next())

    async def _check(self, evidence: set[str]) -> FlotillaError | None:
        if self._anchor.deactivated.is_set():
            return self.mark_lost(f"launch {self._anchor.launch_id} was deactivated")
        units = sorted(self._handles)
        readings = dict(zip(units, await run_all(self._probe_one(u, evidence) for u in units), strict=True))
        if self._lost is not None:
            return self._lost
        # The check-side retirement drop point: a unit retired before or while its probe was in flight is
        # skipped entirely (see retire()). A failed query of a live unit is raised: health is unconfirmed.
        probes: dict[str, UnitProbe] = {}
        failure: FlotillaError | None = None
        for unit, reading in readings.items():
            if unit in self._retired:
                continue
            if isinstance(reading, FlotillaError):
                if failure is None:
                    failure = reading
            else:
                probes[unit] = reading
        if failure is not None:
            raise failure
        for unit, probe in probes.items():  # liveness first: `lost` outranks a voided restart
            if (err := self._liveness(unit, probe)) is not None:
                return err
        for unit, probe in probes.items():
            if (err := self._restart(unit, probe)) is not None:
                return err
        return None

    async def _probe_one(self, unit: str, evidence: set[str]) -> UnitProbe | FlotillaError:
        """One unit's readings, each read once (the restart verdict reuses the process status): instance state,
        a no-op exec, and the main-process status. A failed query is returned as the error rather than raised
        so retirement can still drop the unit afterwards. The exec and process reads are skipped when the
        instance is not `RUNNING`."""
        handle = self._handles[unit]
        try:
            state = await self._platform.get(handle.iid)
        except FlotillaError as exc:
            if not refused_before_effect(exc):
                evidence.add(unit)
            return exc
        if state.status is not InstanceStatus.RUNNING:
            return UnitProbe(state=state)
        attempt = ExecAttempt()
        refused = False
        try:
            noop = await self._platform.exec(
                handle, process.own_spec((BUSYBOX, "true"), timeout_s=NOOP_PROBE_TIMEOUT_S), attempt=attempt
            )
            pid = self._pids.get(unit)
            main = await self._platform.process_status(handle, pid) if pid is not None else None
        except FlotillaError as exc:
            refused = refused_before_effect(exc)
            if refused:
                # Nothing reached the unit: it expired unsent in a queue, or was refused. The probe only reads,
                # so `check()` can repeat the round within its budget.
                unsent = FlotillaError(
                    f"unit {unit} no-op probe was not sent: {exc}",
                    stage="run",
                    category=ErrorCategory.TRANSIENT,
                    retryable=True,
                )
                unsent.__cause__ = exc
                return unsent
            return exc
        finally:
            # Also on cancellation by the check deadline, which is the usual way a slow probe ends.
            if attempt.sent and not refused:
                evidence.add(unit)
        return UnitProbe(state=state, noop=noop, process=main)

    def _liveness(self, unit: str, probe: UnitProbe) -> FlotillaError | None:
        """The unit's health verdict: `lost` when the instance, the exec channel, or the main process is gone.

        Raises when health is unconfirmed: the recorded query error, or a timed-out no-op probe (the backend
        confirmed that read-only probe stopped — a single slow request is not proof that the exec channel is
        dead, so `check()` retries it within its overall deadline, just like transport failures).
        """
        if probe.state.status is not InstanceStatus.RUNNING:
            return self.mark_lost(f"unit {unit} is not running: {describe(probe.state)}")
        assert probe.noop is not None
        if probe.noop.timed_out:
            raise FlotillaError(
                f"unit {unit} no-op probe timed out",
                stage="run",
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            )
        if probe.noop.exit_code != 0:
            return self.mark_lost(f"unit {unit} exec channel unavailable (no-op {probe.noop.exit_code})")
        if probe.process is not None and not probe.process.found:
            pid = self._pids[unit]
            return self.mark_lost(f"unit {unit} main process {pid} not found (exec daemon may have restarted)")
        return None

    def _restart(self, unit: str, probe: UnitProbe) -> FlotillaError | None:
        """If a service with a non-`no` restart policy exited and Docker would restart it, the sample is void."""
        policy = self._plan.units[unit].restart
        main = probe.process
        if policy == "no" or main is None or main.running:
            return None
        code = main.exit_code
        if policy in ("always", "unless-stopped") or (policy == "on-failure" and code != 0):
            return FlotillaError(
                f"{unit}: service with restart={policy} exited (exit code {code}) and Docker would restart it; "
                "flotilla does not restart during a run, so the sample is void",
                stage="run",
                category=ErrorCategory.SERVICE,
                retryable=False,
                service=unit,
            )
        return None

    async def _renew_loop(self) -> None:
        """Renew units with less than `renew_before_s` TTL left to now + ttl. Retry failures with backoff; still failing
        with less than `renew_margin_s` left means `lost`: the platform is about to reclaim the instance."""
        expires = await self._read_expiry()
        while self._lost is None:
            expires = {unit: expiry for unit, expiry in expires.items() if unit not in self._retired}
            if not expires:
                return
            soonest = min(expires.values())
            await self._clock.sleep(max(0.0, _left(soonest, self._clock.now()) - self._renew_before))
            for unit in sorted(u for u, at in expires.items() if _left(at, self._clock.now()) <= self._renew_before):
                renewed = await self._renew(unit, expires[unit])
                if renewed is None:
                    return
                expires[unit] = renewed

    async def _read_expiry(self) -> dict[str, datetime]:
        """Current expiry per unit. If unreadable (or not provided), use "now": renew at once; early is harmless, late
        loses instances."""
        out: dict[str, datetime] = {}
        for unit in sorted(self._handles):
            try:
                state = await self._platform.get(self._handles[unit].iid)
            except FlotillaError as exc:
                log.warning("failed to read expiry of unit %s, renewing now: %s", unit, exc)
                state = None
            out[unit] = state.expires_at if state is not None and state.expires_at is not None else self._clock.now()
        return out

    async def _renew(self, unit: str, current: datetime) -> datetime | None:
        backoff = Backoff(5.0, cap=60.0)
        while True:
            if unit in self._retired:
                return current
            new = self._clock.now() + timedelta(seconds=self._ttl)
            try:
                await self._platform.renew(self._handles[unit].iid, new)
                return new
            except FlotillaError as exc:
                if unit in self._retired:
                    return current
                left = _left(current, self._clock.now())
                if exc.category is ErrorCategory.NOT_FOUND or left <= self._renew_margin:
                    self.mark_lost(f"unit {unit} renewal failed ({left:.0f}s left)", cause=exc)
                    return None
                log.warning("unit %s renewal failed, retrying: %s", unit, exc)
            await self._clock.sleep(min(backoff.next(), max(0.0, left - self._renew_margin)))

    async def _watch_launch(self) -> None:
        await self._anchor.deactivated.wait()
        self.mark_lost(f"launch {self._anchor.launch_id} was deactivated")


def _left(expires_at: datetime, now: datetime) -> float:
    return (expires_at - now).total_seconds()
