"""Unit tests for `core/process.py`: Docker healthcheck verdicts, startup exit detection, depends_on gating and
readiness."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

import pytest

from flotilla.core import process
from flotilla.models.plan import Dependency, ExecContext, Healthcheck, TrialPlan, Unit
from flotilla.platform.base import (
    ErrorCategory,
    ExecOutcomeUnknown,
    ExecResult,
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    InstanceSpec,
    ProcessSpec,
    Resources,
)
from flotilla.testing.platform import FakePlatform, ManualClock

CTX = ExecContext(env={"PATH": "/usr/bin:/bin", "APP": "1"}, uid=1000, gid=1000, cwd="/app")
OK = ExecResult(exit_code=0, stdout=b"", stderr=b"")
FAIL = ExecResult(exit_code=1, stdout=b"", stderr=b"not ready")
TIMEOUT = ExecResult(exit_code=-1, stdout=b"", stderr=b"", timed_out=True)


def _unit(**kw: object) -> Unit:
    base = Unit(image="x@sha256:1", resources=Resources(cpu="1", memory="1Gi"), context=CTX, command=("serve",))
    return replace(base, **kw)  # type: ignore[arg-type]


def _hc(**kw: object) -> Healthcheck:
    return replace(Healthcheck(test=("check",), interval_s=10, timeout_s=5, retries=3), **kw)  # type: ignore[arg-type]


class Script:
    """Script per-service exec results on the fake platform. Healthcheck results come from `health[service]` in call
    order (the last one repeats once exhausted). Other commands succeed. A service's process output (what error
    reports read back) is seeded with `platform.set_process_logs`."""

    def __init__(self, platform: FakePlatform) -> None:
        self.health: dict[str, list[ExecResult]] = {}
        self.calls: dict[str, list[ProcessSpec]] = defaultdict(list)
        self.service_of: dict[str, str] = {}  # iid → service name
        self._n: dict[str, int] = defaultdict(int)
        platform.set_exec_handler(self._exec)

    def _exec(self, iid: str, proc: ProcessSpec) -> ExecResult:
        service = self.service_of[iid]
        self.calls[service].append(proc)
        if proc.argv[:1] == ("check",):
            seq = self.health.get(service, [OK])
            result = seq[min(self._n[service], len(seq) - 1)]
            self._n[service] += 1
            return result
        return OK

    def checks(self, service: str) -> int:
        return self._n[service]


async def _handles(platform: FakePlatform, script: Script, plan: TrialPlan) -> dict[str, InstanceHandle]:
    out = {}
    for name in plan.units:
        h = await platform.create(
            InstanceSpec(
                image="x",
                main=process.main_process(plan.units[name]),
                labels={"flotilla/unit": name},
                timeout_seconds=3600,
                resources=Resources(cpu="1", memory="1Gi"),
                mounts=(),
                external=ExternalPolicy(mode="none"),
            )
        )
        script.service_of[h.iid] = name
        out[name] = h
    return out


def _plan(units: dict[str, Unit], depends_on: dict[str, dict[str, Dependency]] | None = None) -> TrialPlan:
    agent = "main" if "main" in units else next(iter(units))
    plan = TrialPlan(task="t", task_dir=Path("/task"), units=units, depends_on=depends_on or {}, agent_service=agent)
    plan.validate()
    return plan


def _started(platform: FakePlatform, handles: dict[str, InstanceHandle], service: str) -> bool:
    return bool(platform.pids(handles[service].iid))


def _finish(
    platform: FakePlatform, handles: dict[str, InstanceHandle], service: str, exit_code: int, error: str | None = None
) -> None:
    """Make the service's main process exit with `exit_code` (each fake unit has at most one background process)."""
    [pid] = platform.pids(handles[service].iid)
    platform.finish_process(handles[service].iid, pid, exit_code, error=error)


def _seed_logs(platform: FakePlatform, handles: dict[str, InstanceHandle], service: str, data: bytes) -> None:
    """Set the service's main process output, the tail error reports read back."""
    [pid] = platform.pids(handles[service].iid)
    platform.set_process_logs(handles[service].iid, pid, data)


# ───────────────────────────── Single service ─────────────────────────────


@pytest.mark.asyncio
async def test_launch_uses_context_without_wrapper(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"web": _unit()})
    script = Script(platform)
    handles = await _handles(platform, script, plan)
    await process.launch(platform, handles["web"], "web")
    [pid] = platform.pids(handles["web"].iid)
    proc = platform.process_spec(handles["web"].iid, pid)
    assert proc.argv == ("serve",)  # the unit command itself; the backend captures its output
    assert (proc.uid, proc.gid, proc.cwd) == (1000, 1000, "/app")
    assert proc.env == CTX.env
    assert proc.timeout_s is None
    assert platform.calls["exec"] == 0  # no preparation exec


@pytest.mark.asyncio
async def test_launch_on_readonly_rootfs_is_the_same(platform: FakePlatform, clock: ManualClock) -> None:
    # A readonly root filesystem no longer reroutes anything: output is captured by the backend, not written to a
    # file inside the unit.
    plan = _plan({"web": _unit(readonly_rootfs=True)})
    script = Script(platform)
    handles = await _handles(platform, script, plan)
    await process.launch(platform, handles["web"], "web")
    [pid] = platform.pids(handles["web"].iid)
    assert platform.process_spec(handles["web"].iid, pid).argv == ("serve",)


@pytest.mark.asyncio
async def test_tail_reads_last_nbytes_and_decodes(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"web": _unit()})
    script = Script(platform)
    handles = await _handles(platform, script, plan)
    await process.launch(platform, handles["web"], "web")
    [pid] = platform.pids(handles["web"].iid)
    platform.set_process_logs(handles["web"].iid, pid, b"abc\xffdef")
    assert await process.tail(platform, handles["web"], nbytes=4) == "�def"
    assert await process.tail(platform, handles["web"], nbytes=100) == "abc�def"


@pytest.mark.asyncio
async def test_tail_error_is_empty(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"web": _unit()})
    script = Script(platform)
    handles = await _handles(platform, script, plan)
    await process.launch(platform, handles["web"], "web")
    platform.inject_fault("output", FlotillaError("logs unavailable", category=ErrorCategory.TRANSIENT, retryable=True))
    assert await process.tail(platform, handles["web"]) == ""


@pytest.mark.asyncio
async def test_first_check_after_one_interval_then_healthy(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"db": _unit(healthcheck=_hc())})
    script = Script(platform)
    script.health["db"] = [FAIL, OK]
    handles = await _handles(platform, script, plan)
    started = clock.monotonic()
    await clock.run(process.start_all(platform, clock, plan, handles))
    assert script.checks("db") == 2
    assert clock.monotonic() - started == pytest.approx(20.0)  # first failure at 10s, success at 20s


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [126, 127])
async def test_healthcheck_command_cannot_run_fails_immediately(
    platform: FakePlatform, clock: ManualClock, code: int
) -> None:
    plan = _plan({"db": _unit(healthcheck=_hc(start_period_s=60))})
    script = Script(platform)
    script.health["db"] = [ExecResult(exit_code=code, stdout=b"", stderr=b"cannot execute check")]
    handles = await _handles(platform, script, plan)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(process.start_all(platform, clock, plan, handles))
    assert exc.value.category is ErrorCategory.SERVICE
    assert (
        f"healthcheck command cannot run (exit code {code})\n--- healthcheck output ---\ncannot execute check"
        in str(exc.value)
    )
    assert platform.calls["exec"] == 1


@pytest.mark.asyncio
async def test_unhealthy_after_retries_is_service_error_with_logs(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"db": _unit(healthcheck=_hc(retries=3))})
    script = Script(platform)
    for _ in range(2):
        platform.inject_fault("exec", FlotillaError("503", category=ErrorCategory.TRANSIENT, retryable=True))
    script.health["db"] = [FAIL, FAIL, ExecResult(exit_code=1, stdout=b"x" * process.TAIL_BYTES, stderr=b"last\xff")]
    handles = await _handles(platform, script, plan)
    task = asyncio.create_task(process.start_all(platform, clock, plan, handles))
    await clock.advance(1.0)
    _seed_logs(platform, handles, "db", b"FATAL: cannot bind port\n")
    with pytest.raises(FlotillaError) as exc:
        await clock.run(task)
    err = exc.value
    assert (err.stage, err.category, err.retryable, err.service) == ("start", ErrorCategory.SERVICE, False, "db")
    assert "(2 rounds skipped: exec channel unavailable)" in str(err)
    output = "x" * (process.TAIL_BYTES - 5) + "last�"
    assert f"--- healthcheck output ---\n{output}\n--- log tail ---\nFATAL: cannot bind port" in str(err)
    assert script.checks("db") == 3


@pytest.mark.asyncio
async def test_log_read_failure_does_not_mask_the_error(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"db": _unit(healthcheck=_hc(retries=1))})
    script = Script(platform)
    script.health["db"] = [FAIL]
    handles = await _handles(platform, script, plan)
    task = asyncio.create_task(process.start_all(platform, clock, plan, handles))
    await clock.advance(1.0)
    platform.inject_fault("output", FlotillaError("logs unavailable", category=ErrorCategory.TRANSIENT, retryable=True))
    with pytest.raises(FlotillaError) as exc:
        await clock.run(task)
    assert exc.value.category is ErrorCategory.SERVICE and "healthcheck failed" in str(exc.value)


@pytest.mark.asyncio
async def test_timed_out_check_counts_as_failure(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"db": _unit(healthcheck=_hc(retries=2))})
    script = Script(platform)
    script.health["db"] = [TIMEOUT]
    handles = await _handles(platform, script, plan)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(process.start_all(platform, clock, plan, handles))
    assert exc.value.category is ErrorCategory.SERVICE and "(last: timeout)" in str(exc.value)


@pytest.mark.asyncio
async def test_start_period_failures_not_counted_and_use_start_interval(
    platform: FakePlatform, clock: ManualClock
) -> None:
    # start_period 60s, start_interval 5s: failures in the first 60s do not count toward retries=1; first check at 5s.
    plan = _plan({"db": _unit(healthcheck=_hc(retries=1, start_period_s=60, start_interval_s=5))})
    script = Script(platform)
    script.health["db"] = [FAIL] * 11 + [OK]  # 11 failures at 5,10,...,55; the one at 60s succeeds
    handles = await _handles(platform, script, plan)
    started = clock.monotonic()
    await clock.run(process.start_all(platform, clock, plan, handles))
    assert script.checks("db") == 12
    assert clock.monotonic() - started == pytest.approx(60.0)


@pytest.mark.asyncio
async def test_transient_exec_error_is_skipped_not_counted(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"db": _unit(healthcheck=_hc(retries=1))})
    script = Script(platform)
    handles = await _handles(platform, script, plan)
    await process.launch(platform, handles["db"], "db")  # start the main process; launch does no exec
    platform.inject_fault("exec", FlotillaError("503", category=ErrorCategory.TRANSIENT, retryable=True))
    await clock.run(
        process.wait_healthy(platform, clock, handles["db"], "db", plan.units["db"], started_at=clock.monotonic())
    )
    assert script.checks("db") == 1  # 1st lost to an exec channel error, 2nd succeeds; retries=1 not unhealthy


@pytest.mark.asyncio
async def test_process_exit_during_healthcheck_fails_fast(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"db": _unit(healthcheck=_hc(retries=100))})
    script = Script(platform)
    script.health["db"] = [FAIL]
    handles = await _handles(platform, script, plan)
    task = asyncio.create_task(process.start_all(platform, clock, plan, handles))
    await clock.advance(1.0)
    _finish(platform, handles, "db", 137)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(task)
    assert "exited during healthcheck (exit code 137)" in str(exc.value) and exc.value.category is ErrorCategory.SERVICE
    assert script.checks("db") == 1  # does not wait for all 100


@pytest.mark.asyncio
async def test_the_exec_daemon_exit_reason_reaches_the_log(
    platform: FakePlatform, clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    # A process that never started leaves nothing in the log tail, so execd's `error` is the only record of why.
    plan = _plan({"db": _unit(healthcheck=_hc(retries=100))})
    script = Script(platform)
    script.health["db"] = [FAIL]
    handles = await _handles(platform, script, plan)
    task = asyncio.create_task(process.start_all(platform, clock, plan, handles))
    await clock.advance(1.0)
    with caplog.at_level(logging.WARNING, logger="flotilla.core.process"):
        _finish(platform, handles, "db", 255, error="fork/exec /gone: no such file or directory")
        with pytest.raises(FlotillaError):
            await clock.run(task)
    assert any("fork/exec /gone: no such file or directory" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_lost_process_record_is_retryable(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"db": _unit(healthcheck=_hc())})
    script = Script(platform)
    script.health["db"] = [FAIL]
    handles = await _handles(platform, script, plan)
    task = asyncio.create_task(process.start_all(platform, clock, plan, handles))
    await clock.advance(1.0)
    platform.lose_processes(handles["db"].iid)  # exec daemon restarted and lost its records
    with pytest.raises(FlotillaError) as exc:
        await clock.run(task)
    assert exc.value.retryable and exc.value.category is ErrorCategory.TRANSIENT


# ───────────────────────────── Gating and readiness ─────────────────────────────


@pytest.mark.asyncio
async def test_dependent_starts_only_after_dependency_healthy(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan(
        {"db": _unit(healthcheck=_hc()), "app": _unit()},
        {"app": {"db": Dependency("service_healthy")}},
    )
    script = Script(platform)
    script.health["db"] = [FAIL, FAIL, OK]
    handles = await _handles(platform, script, plan)
    task = asyncio.create_task(process.start_all(platform, clock, plan, handles))
    await clock.advance(25.0)
    assert not _started(platform, handles, "app")  # db not healthy yet
    await clock.advance(5.0)
    assert _started(platform, handles, "app")  # 30s: db healthy, app starts
    await clock.run(task)


@pytest.mark.asyncio
async def test_completed_successfully_waits_for_exit_zero(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan(
        {"init": _unit(command=("migrate",)), "app": _unit()},
        {"app": {"init": Dependency("service_completed_successfully")}},
    )
    script = Script(platform)
    handles = await _handles(platform, script, plan)
    task = asyncio.create_task(process.start_all(platform, clock, plan, handles, poll_interval_s=2.0))
    await clock.advance(7.0)
    assert not _started(platform, handles, "app")
    _finish(platform, handles, "init", 0)
    await clock.run(task)
    assert _started(platform, handles, "init") and _started(platform, handles, "app")


@pytest.mark.asyncio
async def test_one_shot_nonzero_exit_fails_trial(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan(
        {"init": _unit(command=("migrate",)), "app": _unit()},
        {"app": {"init": Dependency("service_completed_successfully")}},
    )
    script = Script(platform)
    handles = await _handles(platform, script, plan)
    task = asyncio.create_task(process.start_all(platform, clock, plan, handles))
    await clock.advance(1.0)
    _seed_logs(platform, handles, "init", b"migration 0042 failed\n")
    _finish(platform, handles, "init", 3)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(task)
    assert exc.value.service == "init" and "one-shot service exit code 3" in str(exc.value) and "0042" in str(exc.value)
    assert not _started(platform, handles, "app")  # dependent never started


@pytest.mark.asyncio
async def test_optional_dependency_failure_does_not_block(platform: FakePlatform, clock: ManualClock) -> None:
    # A failed required: false dependency does not block dependents; but under readiness (up --wait) the failed service
    # itself still fails the trial.
    plan = _plan(
        {"metrics": _unit(healthcheck=_hc(retries=1)), "app": _unit()},
        {"app": {"metrics": Dependency("service_healthy", required=False)}},
    )
    script = Script(platform)
    script.health["metrics"] = [FAIL]
    handles = await _handles(platform, script, plan)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(process.start_all(platform, clock, plan, handles))
    assert exc.value.service == "metrics"


@pytest.mark.asyncio
async def test_failed_optional_dependency_reports_its_own_error(platform: FakePlatform, clock: ManualClock) -> None:
    # When an optional dependency fails, dependents do not report "dependency unmet"; but readiness (up --wait) requires
    # every one-shot service to exit 0, so the trial fails with init's own error. Whether the dependent got to start is
    # irrelevant (the trial fails anyway), so it is not asserted.
    # The real "does not block" case for an optional dependency is its absence; see
    # test_plan.py::test_absent_optional_dependency_is_valid.
    plan = _plan(
        {"init": _unit(command=("seed",)), "app": _unit()},
        {"app": {"init": Dependency("service_completed_successfully", required=False)}},
    )
    script = Script(platform)
    handles = await _handles(platform, script, plan)
    task = asyncio.create_task(process.start_all(platform, clock, plan, handles))
    await clock.advance(1.0)
    _seed_logs(platform, handles, "init", b"seed failed\n")
    _finish(platform, handles, "init", 1)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(task)
    assert exc.value.service == "init" and "seed failed" in str(exc.value)


@pytest.mark.asyncio
async def test_ready_waits_for_unawaited_healthcheck(platform: FakePlatform, clock: ManualClock) -> None:
    # No service waits on it with service_healthy, but readiness matches up --wait: it must be healthy too.
    plan = _plan({"target": _unit(healthcheck=_hc()), "main": _unit()})
    script = Script(platform)
    script.health["target"] = [FAIL, FAIL, OK]
    handles = await _handles(platform, script, plan)
    started = clock.monotonic()
    await clock.run(process.start_all(platform, clock, plan, handles))
    assert clock.monotonic() - started == pytest.approx(30.0)


@pytest.mark.asyncio
async def test_unit_without_process_is_started_immediately(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"judge": _unit(command=None), "main": _unit()}, {"main": {"judge": Dependency("service_started")}})
    script = Script(platform)
    handles = await _handles(platform, script, plan)
    await clock.run(process.start_all(platform, clock, plan, handles))
    assert _started(platform, handles, "main") and not _started(platform, handles, "judge")


@pytest.mark.asyncio
async def test_failure_cancels_other_waiters(platform: FakePlatform, clock: ManualClock) -> None:
    # When one service fails, other services still awaiting healthchecks stop checking.
    plan = _plan({"bad": _unit(healthcheck=_hc(retries=1)), "slow": _unit(healthcheck=_hc(retries=100))})
    script = Script(platform)
    script.health["bad"] = [FAIL]
    script.health["slow"] = [FAIL]
    handles = await _handles(platform, script, plan)
    with pytest.raises(FlotillaError):
        await clock.run(process.start_all(platform, clock, plan, handles))
    checks = script.checks("slow")
    await clock.advance(600.0)
    assert script.checks("slow") == checks


# ───────────────────────────── Deadlines ─────────────────────────────


# ───────────────────────────── Review regressions ─────────────────────────────


@pytest.mark.asyncio
async def test_one_shot_with_healthcheck_only_waits_for_exit(platform: FakePlatform, clock: ManualClock) -> None:
    # A service depended on via service_completed_successfully has a healthcheck (e.g. image HEALTHCHECK) that keeps
    # failing: Compose only looks at its exit code; exiting 0 satisfies it and the healthcheck plays no part.
    plan = _plan(
        {"init": _unit(command=("migrate",), healthcheck=_hc(retries=1)), "app": _unit()},
        {"app": {"init": Dependency("service_completed_successfully")}},
    )
    script = Script(platform)
    script.health["init"] = [FAIL]
    handles = await _handles(platform, script, plan)
    task = asyncio.create_task(process.start_all(platform, clock, plan, handles))
    await clock.advance(30.0)
    _finish(platform, handles, "init", 0)
    await clock.run(task)
    assert script.checks("init") == 0


@pytest.mark.asyncio
async def test_mixed_health_and_completion_dependencies(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan(
        {"init": _unit(healthcheck=_hc()), "early": _unit(), "late": _unit()},
        {
            "early": {"init": Dependency("service_healthy")},
            "late": {"init": Dependency("service_completed_successfully")},
        },
    )
    script = Script(platform)
    handles = await _handles(platform, script, plan)
    work = asyncio.create_task(process.start_all(platform, clock, plan, handles))
    try:
        await clock.advance(10)
        assert _started(platform, handles, "early")
        assert not _started(platform, handles, "late")
        _finish(platform, handles, "init", 0)
        await clock.run(work)
        assert _started(platform, handles, "late")
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


@pytest.mark.asyncio
async def test_unknown_healthcheck_outcome_fails_without_replay(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"web": _unit(healthcheck=_hc())})
    script = Script(platform)
    handles = await _handles(platform, script, plan)
    work = asyncio.create_task(process.start_all(platform, clock, plan, handles))
    await clock.advance(1)
    platform.inject_fault("exec", ExecOutcomeUnknown("healthcheck stop unconfirmed", command_id="check-1"))
    calls = platform.calls["exec"]
    with pytest.raises(FlotillaError, match="stop unconfirmed") as error:
        await clock.run(work)
    assert not error.value.retryable
    await clock.advance(30)
    assert platform.calls["exec"] == calls + 1


@pytest.mark.asyncio
async def test_instance_gone_at_launch_is_retryable(platform: FakePlatform, clock: ManualClock) -> None:
    plan = _plan({"web": _unit()})
    script = Script(platform)
    handles = await _handles(platform, script, plan)
    gone = FlotillaError("404", category=ErrorCategory.NOT_FOUND, retryable=False)
    platform.inject_fault("start", gone)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(process.start_all(platform, clock, plan, handles))
    err = exc.value
    assert (err.stage, err.category, err.retryable, err.service) == ("start", ErrorCategory.TRANSIENT, True, "web")


@pytest.mark.asyncio
async def test_no_background_polling_after_failure(platform: FakePlatform, clock: ManualClock) -> None:
    # After one service fails, exit detection and healthchecks for other services stop and do not hit the platform after
    # start_all returns.
    plan = _plan(
        {"bad": _unit(healthcheck=_hc(retries=1)), "init": _unit(command=("migrate",)), "app": _unit()},
        {"app": {"init": Dependency("service_completed_successfully")}},
    )
    script = Script(platform)
    script.health["bad"] = [FAIL]
    handles = await _handles(platform, script, plan)
    with pytest.raises(FlotillaError):
        await clock.run(process.start_all(platform, clock, plan, handles))
    calls = (platform.calls["status"], platform.calls["exec"])
    await clock.advance(600.0)
    assert (platform.calls["status"], platform.calls["exec"]) == calls


@pytest.mark.asyncio
async def test_healthy_check_after_process_exit_is_failure(platform: FakePlatform, clock: ManualClock) -> None:
    # Checks like `test -f /ready` still succeed after the main process exits; in Docker the container has exited and
    # up --wait errors.
    plan = _plan({"web": _unit(healthcheck=_hc())})
    script = Script(platform)
    script.health["web"] = [OK]
    handles = await _handles(platform, script, plan)
    task = asyncio.create_task(process.start_all(platform, clock, plan, handles))
    await clock.advance(1.0)
    _finish(platform, handles, "web", 0)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(task)
    assert exc.value.category is ErrorCategory.SERVICE and "process exited during healthcheck" in str(exc.value)


@pytest.mark.asyncio
async def test_first_failure_is_deterministic(platform: FakePlatform, clock: ManualClock) -> None:
    # Two services unhealthy at the same moment: always report the same one (by name order), independent of set
    # iteration order.
    plan = _plan({"b": _unit(healthcheck=_hc(retries=1)), "a": _unit(healthcheck=_hc(retries=1))})
    seen = set()
    for _ in range(5):
        script = Script(platform)
        script.health = {"a": [FAIL], "b": [FAIL]}
        handles = await _handles(platform, script, plan)
        with pytest.raises(FlotillaError) as exc:
            await clock.run(process.start_all(platform, clock, plan, handles))
        seen.add(exc.value.service)
    assert seen == {"a"}
