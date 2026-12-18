"""One run of a task (design chapter 6): plan it, then open, Setup, Actors, collect, verify, `verdict.json`."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import monotonic
from typing import Any, Literal

from flotilla import _trace
from flotilla.compose.definition import load_definition, substitute
from flotilla.compose.plan_task import (
    DEFAULT_RESOURCES,
    EnvironmentResources,
    ImageConfigSource,
    UnimplementedCompose,
    plan_task,
)
from flotilla.compose.task import TaskError, load_environment
from flotilla.compose.verifier import resolve_verifier_environment
from flotilla.config import PlatformConfig
from flotilla.core.admission import admission_errors
from flotilla.core.waiting import Aborted, Expired, within
from flotilla.flow.harness import ActorReport, ActorService, Harness, HarnessCapabilities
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
from flotilla.models.platform import ErrorCategory, ExternalPolicy, FlotillaError, Resources, SharedVolume
from flotilla.models.task import ActorSpec, TaskDefinition
from flotilla.platform.base import Clock
from flotilla.platform.clock import SystemClock
from flotilla.runtime.client import Fleet, with_options
from flotilla.runtime.environment import Environment, Service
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
    """One run's choices: the run-level fields, and `config`, the run's own source of the task's configuration.

    `config` is in `task.toml`'s shape; a field it writes replaces the task's field of the same name and
    anything it leaves out keeps the task's value. `harnesses` binds each Actor to one harness. Planning alone
    may leave it empty, which skips the harness checks and mounts; a run refuses unless every Actor is bound.
    Planning reads neither `run_id` nor `output_dir`.
    """

    run_id: str
    output_dir: Path
    harnesses: Mapping[str, Harness] = field(default_factory=dict)  # Actor name -> harness
    params: Mapping[str, str] = field(default_factory=dict)
    #: The size of every service whose task declares none.
    default_resources: EnvironmentResources = DEFAULT_RESOURCES
    config: Mapping[str, Any] = field(default_factory=dict)
    timeout_multiplier: float | None = None
    #: The network mode of a task whose `[environment]` names none (`public`, `allowlist`, `no-network`);
    #: None keeps Harbor's `public`.
    default_network_mode: str | None = None
    #: Hosts the run itself needs, added to every phase that does not reach the public network; a
    #: `no-network` phase becomes an allowlist of just these.
    added_hosts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Group:
    """One container group of a run: the trial `open` creates, and the environment section it was read from.

    `warnings` are the Compose fields the dialect kept with a remark, as `path: reason`.
    """

    trial: TrialPlan
    environment: EnvironmentConfig
    warnings: tuple[str, ...] = ()

    @property
    def services(self) -> dict[str, Resources]:
        """Each service of the group and the size it opens with."""
        return {name: unit.resources for name, unit in self.trial.units.items()}

    @property
    def build_timeout_sec(self) -> float:
        """The budget for opening the group: its environment's `build_timeout_sec`."""
        return self.environment.build_timeout_sec


@dataclass(frozen=True)
class Plan:
    """A task planned for one run, with nothing created: the task as the run config wrote it, the group the
    Actors run in and, in `separate` mode, the group grading opens."""

    definition: TaskDefinition  # with the `${VAR}` of the environment tables filled in
    run: Group
    verifier: Group | None
    params: Mapping[str, str]

    @property
    def groups(self) -> tuple[Group, ...]:
        """The groups in the order a run opens them."""
        return (self.run,) if self.verifier is None else (self.run, self.verifier)


async def run(fleet: Fleet, plan: Plan, config: RunConfig, *, clock: Clock | None = None) -> Verdict:
    """Run and grade a planned task; write `verdict.json` and return it.

    `clock` times the Actors' limits (tests pass a manual one); it defaults to the system clock.

    A harness binding that leaves an Actor unbound raises `Refused` before anything is created and writes
    nothing. Cancellation cleans up and writes nothing. The verdict is written before the container groups
    are released: a failed release is a run error and does not change what was written.
    """
    _require_bound(plan.definition, config.harnesses)
    if config.output_dir.exists() and (not config.output_dir.is_dir() or any(config.output_dir.iterdir())):
        raise Refused(f"output_dir is not empty: {config.output_dir}", origin="flow")
    groups: list[Environment] = []
    try:
        verdict = await _execute(fleet, config, plan, groups, clock or SystemClock())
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


def plan(platform: PlatformConfig, configs: ImageConfigSource, task: Path, config: RunConfig) -> Plan:
    """Refuse everything that needs no sandbox, as `Refused`, before anything is created (design 6.3).

    Reads the task directory and, through `configs`, each image's config; nothing else leaves the process.
    """
    params = dict(config.params)
    try:
        definition = load_definition(
            task,
            params=params,
            run_config=config.config,
            timeout_multiplier=config.timeout_multiplier,
            default_network_mode=config.default_network_mode,
            egress_allowlist=platform.egress_allowlist,
            added_hosts=config.added_hosts,
        )
    except TaskError as exc:
        raise Refused(str(exc)) from exc
    if config.harnesses:
        _require_bound(definition, config.harnesses)
        for actor in definition.actors:
            _check_capabilities(actor.name, actor, config.harnesses[actor.name].capabilities)
    try:
        definition = _bound(definition, params)
    except KeyError as exc:
        raise Refused(f"environment: ${{{exc.args[0]}}} has no value in params and no default") from None

    mounts = {
        actor.service: tuple(config.harnesses[actor.name].mounts)
        for actor in definition.actors
        if actor.name in config.harnesses
    }
    caps = platform.platform_capabilities()
    root = definition.path
    spec = definition.config

    def group(directory: Path, environment: EnvironmentConfig, *, implicit_main: bool) -> Group:
        return _group(
            configs,
            definition,
            params,
            directory,
            environment,
            mounts,
            config.default_resources,
            implicit_main=implicit_main,
        )

    acting = group(TaskPaths(root).environment_dir, spec.environment, implicit_main=definition.harbor_form)
    if acting.trial.agent_or_none is None and (definition.collect is None or definition.verify is None):
        raise Refused(
            "the built-in collect and verify address the agent service `main`; a task that declares its own "
            "Actors writes tests/collect.py and tests/verify.py"
        )
    verifier = None
    if definition.environment_mode == "separate":
        separate = resolve_verifier_environment(spec, TaskPaths(root))
        assert separate is not None, "separate mode always resolves a verifier environment"
        verifier = group(separate.directory, separate.config, implicit_main=True)
        if spec.verifier.environment is not None:
            for name in spec.verifier.environment.services:
                if name not in verifier.trial.units:
                    raise Refused(f"verifier.environment.services.{name}: the verifier group has no service {name!r}")
    # The opening policy is admission's; the acting and grading phases switch to theirs later, so check them here.
    # A separate verifier group is only ever graded in, so it opens with the grading policy.
    declared = _phase_policy(spec.environment)
    if verifier is not None:
        grading = _phase_policy(spec.verifier, declared)
        verifier = replace(verifier, trial=replace(verifier.trial, external=grading))
    for phase, policy in (
        ("agent", _phase_policy(spec.agent, declared)),
        ("verifier", _phase_policy(spec.verifier, declared)),
    ):
        if policy.mode not in caps.external_forms:
            raise Refused(
                f"[{phase}] network_mode needs egress {policy.mode!r}, which this deployment cannot express",
                origin="platform",
            )
    # Admission is the runtime's at open too; here it refuses what the deployment cannot create before anything is.
    for each in (acting, verifier):
        if each is not None and (refused := list(admission_errors(each.trial, caps))):
            raise Refused(f"{each.trial.task}: " + "; ".join(refused), origin="platform")
    return Plan(definition, acting, verifier, params)


def _require_bound(definition: TaskDefinition, harnesses: Mapping[str, Harness]) -> None:
    actors = sorted(actor.name for actor in definition.actors)
    if sorted(harnesses) != actors:
        raise Refused(f"harnesses must bind each Actor once; this task's are {actors}", origin="flow")


def _group(
    configs: ImageConfigSource,
    definition: TaskDefinition,
    params: Mapping[str, str],
    directory: Path,
    environment: EnvironmentConfig,
    mounts: Mapping[str, tuple[SharedVolume, ...]],
    default_resources: EnvironmentResources,
    *,
    implicit_main: bool,
) -> Group:
    """One environment's Compose input resolved into the trial `open` would run, with this run's choices folded
    in."""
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
        declared = {name: svc.resources for name, svc in task.project.services.items()}
        trial = plan_task(task, definition.path, configs=configs, resources=default_resources.for_services(declared))
        known = set(trial.units)
        trial = with_options(
            trial, OpenOptions(external_mounts={name: value for name, value in mounts.items() if name in known})
        )
        trial.validate()
    except UnimplementedCompose as exc:
        raise Refused(str(exc), origin="flow") from exc
    except OSError as exc:
        raise Refused(str(exc), origin="platform") from exc
    except ValueError as exc:
        raise Refused(f"{task.name} does not resolve to a consistent trial: {exc}") from exc
    notes = (f"{f.path}: {f.reason}" for f in (*task.findings, *task.project.findings) if f.kind == "note")
    return Group(trial, environment, tuple(notes))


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


def _budgets(definition: TaskDefinition) -> dict[str, float]:
    """Each script phase's budget: `[verifier].setup_timeout_sec` and `collect_timeout_sec`, each defaulting
    to `[verifier].timeout_sec`, which also bounds verify."""
    verifier = definition.config.verifier
    return {
        "setup": verifier.timeout_sec if verifier.setup_timeout_sec is None else verifier.setup_timeout_sec,
        "collect": verifier.timeout_sec if verifier.collect_timeout_sec is None else verifier.collect_timeout_sec,
        "verify": verifier.timeout_sec,
    }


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


async def _execute(fleet: Fleet, config: RunConfig, plans: Plan, groups: list[Environment], clock: Clock) -> Verdict:
    definition, out = plans.definition, config.output_dir
    task = definition.config
    budgets = _budgets(definition)
    actors = {actor.name: actor.service for actor in definition.actors}
    reports: dict[str, ActorReport] = {}
    durations: dict[str, float] = {}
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
            with _timed("setup", durations):
                await _run_script("setup", definition.setup, environment, definition, actors, out, budgets["setup"])
            running = "flow"

        phase = "actors"
        specs = [
            await _bind_actor(
                environment.service(actor.service),
                plans.run.trial.units[actor.service].context,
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
        with _timed("collect", durations):
            if definition.collect is not None:
                running = "task"
                await _run_script(
                    "collect", definition.collect, environment, definition, actors, out, budgets["collect"]
                )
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
        with _timed("verify", durations):
            if definition.verify is not None:
                running = "task"
                graded = await _run_script(
                    "verify", definition.verify, environment, definition, actors, out, budgets["verify"]
                )
                running = "flow"
            else:
                graded = await asyncio.wait_for(
                    harbor_verify(definition, environment, out, timeout=budgets["verify"]),
                    budgets["verify"],
                )
        if not isinstance(graded, Result):
            raise _TaskFault(f"tests/verify.py returned {type(graded).__name__}; it must return ctx.result(...)")
        result = graded
    except Exception as failure:
        return _unscored(config, definition, reports, durations, phase, running, failure)
    return Verdict(
        "scored",
        reports,
        result.rewards,
        result.by_actor,
        result.evidence,
        durations=durations,
        config=config.config or None,
        timeout_multiplier=config.timeout_multiplier,
    )


@contextmanager
def _timed(phase: ScriptPhase, durations: dict[str, float]) -> Iterator[None]:
    """One script phase as the span `flow.<phase>`, its duration into `durations` whether it ends or fails.

    `flotilla.timed_out` says whether the phase ran out of its budget; the commands it ran are `sandbox.exec`
    spans beneath it, with their exit codes.
    """
    began = monotonic()
    timed_out = False
    with _trace.span(f"flow.{phase}") as current:
        try:
            yield
        except TimeoutError:
            timed_out = True
            raise
        finally:
            durations[phase] = monotonic() - began
            current.set_attribute("flotilla.timed_out", timed_out)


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


async def _open(fleet: Fleet, group: Group, run_id: str) -> Environment:
    options = OpenOptions(request_id=run_id, startup_timeout=group.build_timeout_sec)
    return await fleet.open(group.trial, options)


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
    `timeout` and the run goes on to be graded, as Harbor grades an agent that timed out. A harness
    that exposes `budget_exhausted` (see `Harness.run`) ends the same way as `budget` once it sets
    that event.
    """
    service = ActorService(environment.service(actor.service))
    spent = getattr(harness, "budget_exhausted", None)
    with _trace.span(f"actor.{actor.name}", {"flotilla.service": actor.service}) as acting:
        began = clock.monotonic()
        try:
            report = await within(
                clock,
                actor.timeout_sec,
                harness.run(actor, service, out / "actor" / actor.name),
                abort=() if spent is None else (spent,),
            )
        except (Expired, Aborted) as end:
            for process in service._processes:
                await process.stop()
            report = ActorReport("timeout" if isinstance(end, Expired) else "budget", clock.monotonic() - began)
        acting.set_attribute("flotilla.end_reason", report.reason)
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
    durations: Mapping[str, float],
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
            origin = "platform" if isinstance(raised.__cause__, (FlotillaError, OSError)) else "task"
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
            elif budget := _budgets(definition).get(phase):
                origin, reason = "task", str(exc) or f"the phase exceeded its budget ({budget:g} s)"
            else:
                origin, reason = running, str(exc) or "the phase ran out of time"
        case FlotillaError() as raised:
            # SERVICE covers a service that did not come up: the task's own fault, not the platform's.
            origin = "task" if raised.category is ErrorCategory.SERVICE else "platform"
            reason = f"{type(exc).__name__}: {exc}"
            retryable = raised.category not in (ErrorCategory.INVALID, ErrorCategory.SERVICE)
        case CleanupError():
            origin = "platform"
            reason, retryable = f"{type(exc).__name__}: {exc}", True
        case _:
            _logger.error("flow: the %s phase raised", phase, exc_info=failure)
            reason, retryable, origin = f"{type(exc).__name__}: {exc}", False, running
    return Verdict(
        "infra" if retryable is not None else "invalid",
        reports,
        durations=durations,
        phase=phase,
        origin=origin,
        reason=reason,
        retryable=retryable,
        config=config.config or None,
        timeout_multiplier=config.timeout_multiplier,
    )


def _cause(failure: BaseException) -> BaseException:
    """The first failure out of an `ExceptionGroup`, which is how concurrent Actors report one."""
    while isinstance(failure, ExceptionGroup):
        failure = failure.exceptions[0]
    return failure
