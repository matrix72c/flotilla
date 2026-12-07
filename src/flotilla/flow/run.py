"""The nine steps of design 2.3 over one task."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import monotonic
from typing import Any, Literal, get_args

from flotilla.compose.definition import load_definition, substitute
from flotilla.compose.plan_task import DEFAULT_RESOURCES, EnvironmentResources, UnimplementedCompose
from flotilla.compose.task import TaskError, load_environment
from flotilla.compose.verifier import resolve_verifier_environment
from flotilla.config import PlatformConfig
from flotilla.core.waiting import Expired, within
from flotilla.deployment import Deployment
from flotilla.flow.harness import ActorReport, Harness, HarnessCapabilities
from flotilla.flow.verdict import Origin, Phase, Verdict
from flotilla.models.harbor import (
    BaselineNetworkPolicyConfig,
    EnvironmentConfig,
    MCPServerConfig,
    NetworkMode,
    PhaseNetworkPolicyConfig,
    TaskPaths,
)
from flotilla.models.plan import ExecContext, TrialPlan
from flotilla.models.platform import ErrorCategory, ExternalPolicy, FlotillaError, SharedVolume
from flotilla.models.task import ActorSpec, TaskDefinition
from flotilla.platform.base import Clock
from flotilla.platform.clock import SystemClock
from flotilla.runtime.client import Flotilla, with_options
from flotilla.runtime.environment import Environment, Process, Service
from flotilla.runtime.types import CleanupError, OpenOptions
from flotilla.verifier import Infra, Result
from flotilla.verifier.ctx import Context, UnknownService
from flotilla.verifier.harbor import harbor_collect, harbor_verify
from flotilla.verifier.load import ScriptError, load_script

_logger = logging.getLogger(__name__)

ScriptPhase = Literal["setup", "collect", "verify"]


class Refused(ValueError):
    """A planning error, raised before anything is created; `origin` is whose it is, as in a verdict."""

    def __init__(self, message: str, *, origin: Origin = "task") -> None:
        super().__init__(message)
        self.origin = origin


class _TaskFault(ValueError):
    """A task-definition error found only once a sandbox exists: the run is `invalid`, not `infra`."""


@dataclass(frozen=True)
class RunConfig:
    """Design 2.2, with the harness bindings already resolved to one harness per Actor."""

    task: Path
    run_id: str
    output_dir: Path
    harnesses: Mapping[str, Harness]  # Actor name -> harness; keys are exactly the task's Actors
    params: Mapping[str, str] = field(default_factory=dict)
    resources: Mapping[str, Mapping[str, str]] = field(default_factory=dict)  # service -> cpus, memory_mb
    #: The size of every service whose task declares none.
    default_resources: EnvironmentResources = DEFAULT_RESOURCES
    overrides: Mapping[str, Any] = field(default_factory=dict)
    timeout_multiplier: float | None = None
    timeouts: Mapping[str, float] = field(default_factory=dict)  # setup, collect, verify -> seconds


@dataclass(frozen=True)
class _Group:
    """One container group: the plan `open` takes, and the environment section it was read from."""

    plan: TrialPlan
    environment: EnvironmentConfig


@dataclass(frozen=True)
class _Plans:
    definition: TaskDefinition  # with the `${VAR}` of the environment tables filled in
    run: _Group
    verifier: _Group | None  # `separate` mode only
    params: Mapping[str, str]
    platform: PlatformConfig


async def run(deployment: Deployment, fleet: Flotilla, config: RunConfig, *, clock: Clock | None = None) -> Verdict:
    """Plan, run and grade the task; write `verdict.json` and return it.

    `clock` times the Actors' limits (tests pass a manual one); it defaults to the system clock.

    A planning error raises `Refused` before anything is created and writes nothing. Cancellation cleans
    up and writes nothing. The verdict is written before the container groups are released: a
    failed release is a run error and does not change what was written.
    """
    plans = _plan(deployment, config)
    (config.output_dir / "verdict.json").unlink(missing_ok=True)
    groups: list[Environment] = []
    try:
        verdict = await _execute(fleet, config, plans, groups, clock or SystemClock())
        config.output_dir.mkdir(parents=True, exist_ok=True)
        verdict.write(config.output_dir / "verdict.json")
    except BaseException as failure:
        try:
            await _release(groups)
        except Exception as cleanup:
            failure.add_note(f"releasing the environments also failed: {cleanup!r}")
        raise
    await _release(groups)
    return verdict


def _plan(deployment: Deployment, config: RunConfig) -> _Plans:
    """Refuse everything that needs no sandbox, as `Refused`, before anything is created."""
    platform = deployment.config
    params = dict(config.params)
    _check_timeouts(config.timeouts)
    try:
        definition = load_definition(
            config.task, params=params, overrides=config.overrides, timeout_multiplier=config.timeout_multiplier
        )
    except TaskError as exc:
        raise Refused(str(exc)) from exc
    actors = {actor.name: actor for actor in definition.actors}
    if set(config.harnesses) != set(actors):
        raise Refused(f"harnesses must bind each Actor once; this task's are {sorted(actors)}", origin="flow")
    for name, actor in actors.items():
        _check_capabilities(name, actor, config.harnesses[name].capabilities)
    try:
        definition = _bound(definition, params)
    except KeyError as exc:
        raise Refused(f"environment: ${{{exc.args[0]}}} has no value in params and no default") from None

    resources = _resources(config.resources)
    mounts = {actor.service: tuple(config.harnesses[actor.name].mounts) for actor in definition.actors}
    root = definition.path
    task = definition.config
    run = _group(
        deployment,
        definition,
        params,
        TaskPaths(root).environment_dir,
        task.environment,
        resources,
        mounts,
        config.default_resources,
        implicit_main=definition.harbor_form,
    )
    if run.plan.agent_or_none is None and (definition.collect is None or definition.verify is None):
        raise Refused(
            "the built-in collect and verify address the agent service `main`; a task that declares its own "
            "Actors writes tests/collect.py and tests/verify.py"
        )
    verifier = None
    if definition.environment_mode == "separate":
        separate = resolve_verifier_environment(task, TaskPaths(root))
        assert separate is not None, "separate mode always resolves a verifier environment"
        verifier = _group(
            deployment,
            definition,
            params,
            separate.directory,
            separate.config,
            resources,
            mounts,
            config.default_resources,
            implicit_main=True,
        )
    unknown = set(resources) - set(run.plan.units) - set(verifier.plan.units if verifier else ())
    if unknown:
        raise Refused(f"resources name services the task does not define: {sorted(unknown)}", origin="flow")
    # The opening policy is admission's; the acting and grading phases switch to theirs later, so check them here.
    # A separate verifier group is only ever graded in, so it opens with the grading policy.
    declared = _phase_policy(task.environment)
    if verifier is not None:
        grading = _phase_policy(task.verifier, declared)
        verifier = _Group(replace(verifier.plan, external=grading), verifier.environment)
    forms = platform.platform_capabilities().external_forms
    for phase, policy in (
        ("agent", _phase_policy(task.agent, declared)),
        ("verifier", _phase_policy(task.verifier, declared)),
    ):
        if policy.mode not in forms:
            raise Refused(
                f"[{phase}] network_mode needs egress {policy.mode!r}, which this deployment cannot express",
                origin="platform",
            )
    return _Plans(definition, run, verifier, params, platform)


def _group(
    deployment: Deployment,
    definition: TaskDefinition,
    params: Mapping[str, str],
    directory: Path,
    environment: EnvironmentConfig,
    resources: Mapping[str, dict[str, str]],
    mounts: Mapping[str, tuple[SharedVolume, ...]],
    default_resources: EnvironmentResources,
    *,
    implicit_main: bool,
) -> _Group:
    """One environment's Compose input resolved into the plan `open` would run, with this run's choices folded in."""
    try:
        task = load_environment(
            definition.path,
            directory,
            environment.model_dump(mode="json", exclude_unset=True),
            name=definition.path.name,
            compose_environment=params,
            implicit_main=implicit_main,
        )
    except TaskError as exc:
        raise Refused(str(exc)) from exc
    except (ValueError, OSError, RuntimeError) as exc:
        raise Refused(f"environment: {exc}") from exc
    try:
        plan = deployment.plan_environment(task, definition.path, default_resources=default_resources)
        known = set(plan.units)
        plan = with_options(
            plan,
            OpenOptions(
                resources={name: value for name, value in resources.items() if name in known},
                external_mounts={name: value for name, value in mounts.items() if name in known},
            ),
        )
        plan.validate()
    except UnimplementedCompose as exc:
        raise Refused(str(exc), origin="flow") from exc
    except ValueError as exc:
        raise Refused(f"{task.name} does not resolve to a consistent trial: {exc}") from exc
    return _Group(plan, environment)


def _check_capabilities(name: str, actor: ActorSpec, capabilities: HarnessCapabilities) -> None:
    """An Actor may not ask its harness for what the harness cannot give."""
    if actor.skills and not capabilities.skills:
        raise Refused(f"actors.{name}: runs Skills, which its harness does not support", origin="harness")
    for server in actor.mcp_servers:
        if server.transport not in capabilities.mcp_transports:
            raise Refused(
                f"actors.{name}: MCP server {server.name!r} uses {server.transport}, which its harness cannot run",
                origin="harness",
            )
        if server.headers and not capabilities.mcp_headers:
            raise Refused(
                f"actors.{name}: MCP server {server.name!r} sends headers, which its harness cannot send",
                origin="harness",
            )


def _resources(requested: Mapping[str, Mapping[str, str]]) -> dict[str, dict[str, str]]:
    """`resources.<service>` = `cpus`, `memory_mb`, in the shape a plan's units take."""
    overrides = {}
    for service, values in requested.items():
        if unknown := set(values) - {"cpus", "memory_mb"}:
            raise Refused(f"resources.{service}: only cpus and memory_mb, got {sorted(unknown)}", origin="flow")
        overrides[service] = {
            **({"cpu": str(values["cpus"])} if "cpus" in values else {}),
            **({"memory": f"{values['memory_mb']}MiB"} if "memory_mb" in values else {}),
        }
    return overrides


def _check_timeouts(requested: Mapping[str, Any]) -> None:
    """`timeouts.<phase>` = a budget in seconds, replacing `[verifier].timeout_sec` for that one phase."""
    for phase, budget in requested.items():
        valid = phase in get_args(ScriptPhase) and type(budget) in (int, float) and budget > 0
        if not valid:
            raise Refused(f"timeouts.{phase}: setup, collect or verify, each in positive seconds", origin="flow")


def _budgets(definition: TaskDefinition, config: RunConfig) -> dict[str, float]:
    """Each script phase's budget: the run's own for that phase, else the task's `[verifier].timeout_sec`."""
    default = definition.config.verifier.timeout_sec
    return {phase: config.timeouts.get(phase, default) for phase in get_args(ScriptPhase)}


def _bound(definition: TaskDefinition, params: Mapping[str, str]) -> TaskDefinition:
    """The environment tables with their `${VAR}` filled from `params`.

    Harbor's own collect and verify read them as they stand, and would otherwise see the
    placeholders or, worse, resolve them from the host's environment.
    """

    def filled(env: Mapping[str, str]) -> dict[str, str]:
        return {key: substitute(value, params) for key, value in env.items()}

    config = definition.config
    verifier = config.verifier
    return replace(
        definition,
        config=config.model_copy(
            update={
                "environment": config.environment.model_copy(update={"env": filled(config.environment.env)}),
                "verifier": verifier.model_copy(
                    update={
                        "env": filled(verifier.env),
                        "environment": None
                        if verifier.environment is None
                        else verifier.environment.model_copy(update={"env": filled(verifier.environment.env)}),
                    }
                ),
            }
        ),
    )


async def _execute(
    fleet: Flotilla, config: RunConfig, plans: _Plans, groups: list[Environment], clock: Clock
) -> Verdict:
    definition, out = plans.definition, config.output_dir
    task = definition.config
    budgets = _budgets(definition, config)
    actors = {actor.name: actor.service for actor in definition.actors}
    reports: dict[str, ActorReport] = {}
    phase: Phase = "environment"
    running: Origin = "flow"  # whose code is executing; set while the runtime, a task script or a harness runs
    try:
        running = "platform"
        environment = await _open(fleet, plans.run, config.run_id)
        groups.append(environment)
        running = "flow"
        for actor in definition.actors:
            await _upload_skills(environment.service(actor.service), actor)

        phase = "setup"
        if definition.setup is not None:
            running = "task"
            await _run_script("setup", definition.setup, environment, definition, actors, out, budgets["setup"])
            running = "flow"

        phase = "actors"
        specs = [
            await _bind_actor(
                environment.service(actor.service),
                plans.run.plan.units[actor.service].context,
                actor,
                plans.params,
            )
            for actor in definition.actors
        ]
        declared = _phase_policy(task.environment)
        acting = _phase_policy(task.agent, declared)
        if acting != declared:
            await environment.set_egress(acting)
        running = "harness"
        async with asyncio.TaskGroup() as children:
            for actor in specs:
                children.create_task(_act(config.harnesses[actor.name], actor, environment, out, reports, clock))
        running = "flow"

        phase = "collect"
        grading = _phase_policy(task.verifier, declared)
        if grading != acting:
            await environment.set_egress(grading)
        if definition.collect is not None:
            running = "task"
            await _run_script("collect", definition.collect, environment, definition, actors, out, budgets["collect"])
            running = "flow"
        else:
            await asyncio.wait_for(harbor_collect(definition, environment, out), budgets["collect"])

        phase = "verify"
        if plans.verifier is not None:
            # The run group and the verifier group never exist at the same time.
            await environment.release()
            groups.remove(environment)
            running = "platform"
            environment = await _open(fleet, plans.verifier, config.run_id)
            groups.append(environment)
            running = "flow"
        if definition.verify is not None:
            running = "task"
            graded = await _run_script(
                "verify", definition.verify, environment, definition, actors, out, budgets["verify"]
            )
            running = "flow"
            if not isinstance(graded, Result):
                raise _TaskFault(f"tests/verify.py returned {type(graded).__name__}; it must return ctx.result(...)")
            result = graded
        else:
            result = await asyncio.wait_for(
                harbor_verify(definition, environment, out, timeout=budgets["verify"]),
                budgets["verify"],
            )
    except Exception as failure:
        return _unscored(config, definition, reports, phase, running, failure)
    return Verdict(
        "scored",
        definition.task_hash,
        reports,
        result.rewards,
        result.by_actor,
        result.evidence,
        overrides=config.overrides or None,
        timeout_multiplier=config.timeout_multiplier,
        timeouts=dict(config.timeouts) or None,
    )


def _phase_policy(
    phase: PhaseNetworkPolicyConfig | BaselineNetworkPolicyConfig, inherited: ExternalPolicy | None = None
) -> ExternalPolicy:
    """A phase's egress: `public` reaches whatever the platform allows, `allowlist` exactly its hosts. A phase
    that names no mode keeps the environment's policy, hosts included."""
    if phase.network_mode is None:
        assert inherited is not None, "an environment always has a network mode"
        return inherited
    if phase.network_mode is NetworkMode.NO_NETWORK:
        return ExternalPolicy(mode="none")
    if phase.network_mode is NetworkMode.ALLOWLIST:
        return ExternalPolicy.allowlist(phase.allowed_hosts or ())
    return ExternalPolicy(mode="any")


async def _open(fleet: Flotilla, group: _Group, run_id: str) -> Environment:
    options = OpenOptions(request_id=run_id, startup_timeout=group.environment.build_timeout_sec)
    return await fleet.open(group.plan, options)


async def _release(groups: list[Environment]) -> None:
    """Release every group still open; the first failure surfaces once all have been asked."""
    failure: Exception | None = None
    while groups:
        try:
            await groups.pop().release()
        except Exception as exc:
            failure = failure or exc
    if failure is not None:
        raise failure


async def _upload_skills(service: Service, actor: ActorSpec) -> None:
    """Skills are in place before the agent starts; unpacked as root, as `docker cp` would."""
    for skill in actor.skills:
        await service.upload_dir(skill, f"{actor.skills_dir}/{skill.name}", uid=0, gid=0)


async def _run_script(
    phase: ScriptPhase,
    path: Path,
    environment: Environment,
    definition: TaskDefinition,
    actors: Mapping[str, str],
    out: Path,
    timeout: float,
) -> Any:
    try:
        script = load_script(path, phase)
    except ScriptError:
        raise
    except Exception as exc:
        raise ScriptError(f"{path}: {type(exc).__name__}: {exc}") from exc
    verifier = definition.config.verifier
    ctx = Context(
        phase,
        environment,
        mode=definition.environment_mode,
        actors=actors,
        user=None if verifier.user is None else str(verifier.user),
        env=dict(verifier.env),
        artifacts=out / "artifacts",
        deadline=monotonic() + timeout,
    )
    return await asyncio.wait_for(script(ctx), timeout)


class _ActorService(Service):
    """The service handle an Actor's harness gets: it records every process the harness starts, so the
    flow can stop them when the Actor's time is up."""

    def __init__(self, env: Environment, name: str) -> None:
        super().__init__(env, name)
        self.processes: list[Process] = []

    async def start_process(self, *args: Any, **kwargs: Any) -> Process:
        process = await super().start_process(*args, **kwargs)
        self.processes.append(process)
        return process


async def _act(
    harness: Harness,
    actor: ActorSpec,
    environment: Environment,
    out: Path,
    reports: dict[str, ActorReport],
    clock: Clock,
) -> None:
    """Run one Actor to its end, the flow enforcing its `timeout_sec`.

    At the limit the harness is cancelled and every process it started is stopped with confirmation
    (`Process.stop` reclaims the environment and raises when it cannot confirm); the Actor's end is
    `timeout` and the run goes on to be graded, as Harbor grades an agent that timed out.
    """
    service = _ActorService(environment, actor.service)
    began = clock.monotonic()
    try:
        report = await within(clock, actor.timeout_sec, harness.run(actor, service, out / "actor" / actor.name))
    except Expired:
        for process in service.processes:
            await process.stop()
        report = ActorReport("timeout", clock.monotonic() - began)
    reports[actor.name] = report


async def _bind_actor(service: Service, context: ExecContext, actor: ActorSpec, params: Mapping[str, str]) -> ActorSpec:
    """What the harness receives: placeholders substituted, `user` as `uid:gid`."""
    user = f"{context.uid}:{context.gid}" if actor.user is None else str(actor.user)
    try:
        # Resolved in the service, against the image's own /etc/passwd and /etc/group.
        uid, gid = await service.identity(user)
    except ValueError as exc:
        raise _TaskFault(
            f"actors.{actor.name}.user: cannot resolve {user!r} in service {service.name}: {exc}"
        ) from None
    user = f"{uid}:{gid}"
    return replace(
        actor,
        user=user,
        env={key: substitute(value, params) for key, value in actor.env.items()},
        mcp_servers=tuple(_bind_server(server, params) for server in actor.mcp_servers),
    )


def _bind_server(server: MCPServerConfig, params: Mapping[str, str]) -> MCPServerConfig:
    return server.model_copy(
        update={
            "url": None if server.url is None else substitute(server.url, params),
            "command": None if server.command is None else substitute(server.command, params),
            "args": [substitute(arg, params) for arg in server.args],
            "headers": {key: substitute(value, params) for key, value in server.headers.items()},
        }
    )


def _unscored(
    config: RunConfig,
    definition: TaskDefinition,
    reports: Mapping[str, ActorReport],
    phase: Phase,
    running: Origin,
    failure: Exception,
) -> Verdict:
    """The run's failure as its verdict: a task error is `invalid`, everything else is `infra`.

    `origin` is whose code failed. What was raised says it for an `Infra`, an unknown service, a
    script that does not load and a runtime error; a timeout says it by the phase and the code that
    was executing, `running`; for any other exception that code is all there is.
    """
    exc = _cause(failure)
    retryable: bool | None
    origin: Origin
    match exc:
        case Infra() as raised:
            reason, retryable = raised.reason, raised.retryable
            origin = "platform" if raised.retryable else "task"
        case UnknownService() | ScriptError() | _TaskFault():
            reason, retryable, origin = str(exc), None, "task"
        case TimeoutError():
            retryable = True
            if running == "platform":
                # A group was being opened: the platform admitted no slot for it, or did not start it in time.
                origin, reason = "platform", str(exc) or "the environment did not open in time"
            elif phase == "actors":
                # The flow enforces the Actors' limits itself and grades a timed-out Actor; a `TimeoutError`
                # out of a harness is the harness's own failure, like any other exception it raises.
                retryable = False
                origin, reason = "harness", str(exc) or "the harness raised TimeoutError"
            elif budget := _budgets(definition, config).get(phase):
                origin, reason = "task", str(exc) or f"the phase exceeded its budget ({budget:g} s)"
            else:
                origin, reason = running, str(exc) or "the phase ran out of time"
        case FlotillaError() as raised:
            # SERVICE covers a service that did not come up: the task's own fault, not the platform's.
            origin = "task" if raised.category is ErrorCategory.SERVICE else "platform"
            reason, retryable = f"{type(exc).__name__}: {exc}", True
        case CleanupError():
            origin = "platform"
            reason, retryable = f"{type(exc).__name__}: {exc}", True
        case _:
            _logger.error("flow: the %s phase raised", phase, exc_info=failure)
            reason, retryable, origin = f"{type(exc).__name__}: {exc}", False, running
    return Verdict(
        "infra" if retryable is not None else "invalid",
        definition.task_hash,
        reports,
        phase=phase,
        origin=origin,
        reason=reason,
        retryable=retryable,
        overrides=config.overrides or None,
        timeout_multiplier=config.timeout_multiplier,
        timeouts=dict(config.timeouts) or None,
    )


def _cause(failure: BaseException) -> BaseException:
    """The first failure out of an `ExceptionGroup`, which is how concurrent Actors report one."""
    while isinstance(failure, ExceptionGroup):
        failure = failure.exceptions[0]
    return failure
