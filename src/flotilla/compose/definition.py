"""Read a task directory into a `TaskDefinition` (design 4.1, 4.2, 4.6).

Offline: task scripts are located, never imported, and nothing is substituted into the definition.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, get_args, get_origin

from pydantic import BaseModel, ValidationError

from flotilla.compose.model import MAIN, Finding
from flotilla.compose.parse import ComposeError, read_document
from flotilla.compose.paths import confined, valid_name
from flotilla.compose.task import TaskError, load_environment
from flotilla.compose.verifier import resolve_verifier_environment, verifier_environment_mode
from flotilla.models.harbor import (
    AgentConfig,
    ArtifactConfig,
    EnvironmentConfig,
    TaskConfig,
    TaskPaths,
)
from flotilla.models.task import ActorSpec, EnvironmentMode, TaskDefinition

# The Harbor fields an Actor takes over from `[agent]` and `[environment]` (design 4.1, 4.6).
AGENT_FIELDS = ("timeout_sec", "user")
ENVIRONMENT_FIELDS = ("env", "workdir", "mcp_servers", "skills_dir")
ACTOR_FIELDS = frozenset({"name", "service", "instruction", "trajectory", "skills", *AGENT_FIELDS, *ENVIRONMENT_FIELDS})
SCRIPTS = ("setup", "collect", "verify")
# Deprecated keys Harbor still accepts and renames before validation.
LEGACY: dict[type[BaseModel], frozenset[str]] = {
    TaskConfig: frozenset({"version"}),
    EnvironmentConfig: frozenset({"memory", "storage"}),
}


def load_definition(
    path: Path,
    *,
    params: Mapping[str, str],
    run_config: Mapping[str, Any] | None = None,
    timeout_multiplier: float | None = None,
) -> TaskDefinition:
    """Read, normalize the Harbor form, merge the run config, apply the multiplier, check.

    `run_config` is in `task.toml`'s shape: what it writes replaces the task's field of the same name.

    Raises `TaskError` for every planning error of design 4.2 that needs only the task and the
    parameters (harness and platform checks are the caller's).
    """
    if timeout_multiplier is not None and not timeout_multiplier > 0:
        raise TaskError(f"timeout_multiplier must be positive, got {timeout_multiplier}")
    root = path.resolve()
    try:
        TaskPaths(root).validate_input_tree(root)
        files = sorted(_files(root))
    except (ValueError, RuntimeError, OSError) as exc:
        raise TaskError(f"task input: {exc}") from exc
    given = copy.deepcopy(dict(run_config or {}))
    over = copy.deepcopy(given)
    try:
        raw = tomllib.loads(_inside(root, "task.toml", "task.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise TaskError(f"task.toml: {exc}") from exc

    harbor_form = "actors" not in raw
    actors = _harbor_actor(raw, root) if harbor_form else _actors(raw.pop("actors"))
    _merge_actors(actors, over.pop("actors", {}))
    task = _merge(raw, over)

    task.pop("schema_version", None)  # Metadata, not an input to protocol selection or validation.
    _check_keys(task, TaskConfig, "")
    for name, table in actors.items():
        _check_actor_keys(table, f"actors.{name}")
    scripts = {name: _script(root, name) for name in SCRIPTS}
    _check_scope(task)
    if harbor_form:
        for section, keys in (("agent", AGENT_FIELDS), ("environment", ENVIRONMENT_FIELDS)):
            picked = _pick(actors[MAIN], keys)
            if picked:
                task[section] = {**_table(task, section), **picked}

    config = _validate(TaskConfig, task, "")
    if timeout_multiplier is not None:
        _multiply(config, timeout_multiplier)
    specs = tuple(
        _actor_spec(root, name, table, *_actor_harbor_fields(config, table, harbor_form, timeout_multiplier, name))
        for name, table in actors.items()
    )

    _check_unsupported(root, config)
    environment_mode: EnvironmentMode = verifier_environment_mode(config).value
    bundled = environment_mode == "separate" and _separate_bundles_tests(root, config)
    if scripts["verify"] is None and not bundled and not _inside(root, "tests/test.sh", "tests/test.sh").is_file():
        raise TaskError(
            "tests: neither tests/verify.py nor tests/test.sh, and no separate verifier environment bundles its tests"
        )
    if scripts["collect"] is not None:
        for key, value in (("artifacts", config.artifacts), ("verifier.collect", config.verifier.collect)):
            if value:
                raise TaskError(f"{key}: tests/collect.py collects the evidence; do not also write {key}")
    _check_services(root, config, specs, params, implicit_main=harbor_form)
    _check_placeholders(config, specs, params)

    return TaskDefinition(
        path=root,
        config=config,
        actors=specs,
        environment_mode=environment_mode,
        setup=scripts["setup"],
        collect=scripts["collect"],
        verify=scripts["verify"],
        task_hash=_task_hash(root, config, specs, files),
        run_config=given,
        timeout_multiplier=timeout_multiplier,
        harbor_form=harbor_form,
    )


def substitute(value: str, params: Mapping[str, str]) -> str:
    """`${VAR}` and `${VAR:-default}` from `params`; a missing variable without a default raises KeyError."""

    def resolve(match: re.Match[str]) -> str:
        name, default = match.groups()
        return params[name] if default is None else params.get(name, default)

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}", resolve, value)


def _harbor_actor(raw: dict[str, Any], root: Path) -> dict[str, dict[str, Any]]:
    """The implicit Actor of the Harbor form takes its fields out of `[agent]` and `[environment]` (4.6)."""
    actor: dict[str, Any] = {"name": MAIN, "service": MAIN, "instruction": "instruction.md"}
    if (root / TaskPaths.TRAJECTORY_FILENAME).is_file():
        actor["trajectory"] = TaskPaths.TRAJECTORY_FILENAME
    agent, environment = _table(raw, "agent"), _table(raw, "environment")
    actor |= {key: agent.pop(key) for key in AGENT_FIELDS if key in agent}
    actor |= {key: environment.pop(key) for key in ENVIRONMENT_FIELDS if key in environment}
    return {MAIN: actor}


def _actors(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(actor, dict) for actor in value):
        raise TaskError("actors: expected an array of tables, [[actors]]")
    actors: dict[str, dict[str, Any]] = {}
    for i, actor in enumerate(value):
        name = actor.get("name")
        if not valid_name(name):
            raise TaskError(f"actors[{i}].name: required, letters, digits, '_', '.', '-'; got {name!r}")
        if name in actors:
            raise TaskError(f"actors[{i}].name: Actor {name!r} is declared twice")
        actors[name] = actor
    return actors


def _merge_actors(actors: dict[str, dict[str, Any]], over: Any) -> None:
    if not isinstance(over, Mapping):
        raise TaskError("run config actors: expected a table keyed by Actor name")
    for name, table in over.items():
        if name not in actors:
            raise TaskError(f"run config actors.{name}: the task has no Actor {name!r}")
        if not isinstance(table, Mapping):
            raise TaskError(f"run config actors.{name}: expected a table")
        if table.get("name", name) != name:
            raise TaskError(f"run config actors.{name}.name: the run config cannot rename an Actor")
        actors[name] = _merge(actors[name], table)


def _merge(base: Any, over: Any) -> Any:
    """Tables merge recursively, lists of tables with `name` merge by name, anything else is replaced (2.2)."""
    if isinstance(base, Mapping) and isinstance(over, Mapping):
        return {**base, **{key: _merge(base[key], value) if key in base else value for key, value in over.items()}}
    if _named(base) and _named(over):
        merged = {item["name"]: item for item in base}
        for item in over:
            merged[item["name"]] = _merge(merged[item["name"]], item) if item["name"] in merged else item
        return list(merged.values())
    return over


def _named(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(i, Mapping) and "name" in i for i in value)


def _check_keys(table: Mapping[str, Any], model: type[BaseModel], where: str) -> None:
    """Harbor ignores unknown keys; here they are errors, since they are usually misspelled fields."""
    for key, value in table.items():
        path = f"{where}.{key}" if where else key
        field = model.model_fields.get(key)
        if field is None:
            if key in LEGACY.get(model, ()):
                continue
            raise TaskError(f"{path}: unknown key")
        inner = _model_in(field.annotation)
        if inner is None:
            continue  # a scalar or a free-form table
        if get_origin(field.annotation) is dict and isinstance(value, Mapping):
            for name, item in value.items():  # a table of tables keyed by name, as `[environment.services]`
                if isinstance(item, Mapping):
                    _check_keys(item, inner, f"{path}.{name}")
        elif isinstance(value, Mapping):
            _check_keys(value, inner, path)
        elif isinstance(value, list):
            for i, item in enumerate(value):
                if isinstance(item, Mapping):
                    _check_keys(item, inner, f"{path}[{i}]")


def _model_in(annotation: Any) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return next((m for m in map(_model_in, get_args(annotation)) if m is not None), None)


def _check_actor_keys(table: Mapping[str, Any], where: str) -> None:
    for key in table:
        if key not in ACTOR_FIELDS:
            raise TaskError(f"{where}.{key}: unknown key")
    _check_keys(_pick(table, ENVIRONMENT_FIELDS), EnvironmentConfig, where)


def _check_scope(task: Mapping[str, Any]) -> None:
    for section, keys in (("agent", AGENT_FIELDS), ("environment", ENVIRONMENT_FIELDS)):
        for key in keys:
            if key in _table(task, section):
                raise TaskError(f"{section}.{key}: an Actor field; write it in each Actor (actors.<name>)")


def _multiply(config: TaskConfig, factor: float) -> None:
    """The multiplier reaches every timeout of the task; no limit stays no limit."""
    if config.agent.timeout_sec is not None:
        config.agent.timeout_sec *= factor
    config.verifier.timeout_sec *= factor
    if config.verifier.setup_timeout_sec is not None:
        config.verifier.setup_timeout_sec *= factor
    if config.verifier.collect_timeout_sec is not None:
        config.verifier.collect_timeout_sec *= factor
    for hook in config.verifier.collect:
        hook.timeout_sec *= factor
    config.environment.build_timeout_sec *= factor


def _actor_harbor_fields(
    config: TaskConfig, table: Mapping[str, Any], harbor_form: bool, factor: float | None, name: str
) -> tuple[AgentConfig, EnvironmentConfig]:
    """The Harbor-form Actor reads `[agent]`, `[environment]`; an `[[actors]]` entry goes through the same models."""
    if harbor_form:
        return config.agent, config.environment
    agent = _validate(AgentConfig, _pick(table, AGENT_FIELDS), f"actors.{name}")
    if agent.timeout_sec is not None and factor is not None:
        agent.timeout_sec *= factor
    return agent, _validate(EnvironmentConfig, _pick(table, ENVIRONMENT_FIELDS), f"actors.{name}")


def _actor_spec(
    root: Path, name: str, table: Mapping[str, Any], agent: AgentConfig, environment: EnvironmentConfig
) -> ActorSpec:
    where = f"actors.{name}"
    for key in ("service", "instruction"):
        if not isinstance(table.get(key), str) or not table[key]:
            raise TaskError(f"{where}.{key}: required, a nonempty string")
    skills = table.get("skills", [])
    if not isinstance(skills, list) or not all(isinstance(skill, str) for skill in skills):
        raise TaskError(f"{where}.skills: expected a list of directories in the task")
    if skills and environment.skills_dir is None:
        raise TaskError(f"{where}.skills: needs skills_dir, the directory they are uploaded to")
    instruction = _inside(root, table["instruction"], f"{where}.instruction")
    if not instruction.is_file():
        raise TaskError(f"{where}.instruction: {table['instruction']!r} is not a file in the task")
    trajectory = None
    if "trajectory" in table:
        if not isinstance(table["trajectory"], str) or not table["trajectory"]:
            raise TaskError(f"{where}.trajectory: expected a file in the task")
        trajectory = _inside(root, table["trajectory"], f"{where}.trajectory")
        if not trajectory.is_file():
            raise TaskError(f"{where}.trajectory: {table['trajectory']!r} is not a file in the task")
    skill_dirs = tuple(_inside(root, skill, f"{where}.skills") for skill in skills)
    for skill, directory in zip(skills, skill_dirs, strict=True):
        if not directory.is_dir():
            raise TaskError(f"{where}.skills: {skill!r} is not a directory in the task")
    return ActorSpec(
        name=name,
        service=table["service"],
        instruction=instruction.read_text(),
        timeout_sec=agent.timeout_sec,
        user=None if agent.user is None else str(agent.user),
        env=dict(environment.env),
        workdir=environment.workdir,
        mcp_servers=tuple(environment.mcp_servers),
        skills_dir=environment.skills_dir,
        skills=skill_dirs,
        trajectory=trajectory,
    )


def _check_unsupported(root: Path, config: TaskConfig) -> None:
    """Harbor fields this runner cannot honor (the last column of the 4.1 table)."""

    def refuse(what: str) -> None:
        raise TaskError(f"{what}: Flotilla does not support this yet; the task itself may be valid Harbor")

    if config.steps is not None:
        refuse("steps")
    if config.multi_step_reward_strategy is not None:
        refuse("multi_step_reward_strategy")
    if (root / "steps").exists():
        refuse("steps")


def _separate_bundles_tests(root: Path, config: TaskConfig) -> bool:
    """Harbor's choice of the separate verifier environment; True when its image carries the tests."""
    try:
        definition = resolve_verifier_environment(config, TaskPaths(root))
    except ValueError as exc:
        raise TaskError(f"verifier environment: {exc}") from exc
    if definition is None or not definition.bundled_tests:
        return False
    if definition.config.docker_image is None:  # built from tests/, not from [verifier.environment].docker_image
        compose = definition.directory / "docker-compose.yaml"
        if not compose.is_file():
            raise TaskError("tests/Dockerfile: Flotilla does not support building the separate verifier image")
        try:
            document = read_document(compose)
        except ComposeError as exc:
            raise TaskError(f"tests/docker-compose.yaml: {exc}") from exc
        if isinstance(document, Finding):
            return True  # Planning reports the merge tag; the service set is not known.
        services = document.get("services")
        if not isinstance(services, dict) or MAIN not in services:
            raise TaskError(f"tests/docker-compose.yaml: no {MAIN} service; the separate verifier runs in {MAIN}")
    return True


def _check_services(
    root: Path, config: TaskConfig, specs: tuple[ActorSpec, ...], params: Mapping[str, str], *, implicit_main: bool
) -> None:
    """Actors, service sizes, collect hooks and artifacts name services of the run group; one Actor per service."""
    try:
        run = load_environment(
            root,
            TaskPaths(root).environment_dir,
            config.environment.model_dump(mode="json", exclude_unset=True),
            name=root.name,
            compose_environment=params,
            implicit_main=implicit_main,
        )
    except TaskError:
        raise
    except (ValueError, OSError) as exc:
        raise TaskError(f"environment: {exc}") from exc
    services = run.project.services
    if not services and run.project.rejected:
        return  # A merge tag stopped the read; no service-reference checks are possible.
    owner: dict[str, str] = {}
    for spec in specs:
        if spec.service not in services:
            raise TaskError(f"actors.{spec.name}.service: the run group has no service {spec.service!r}")
        if spec.service in owner:
            raise TaskError(f"actors.{spec.name}.service: {spec.service!r} already runs Actor {owner[spec.service]!r}")
        owner[spec.service] = spec.name
    for name in config.environment.services:
        if name not in services:
            raise TaskError(f"environment.services.{name}: the run group has no service {name!r}")
    for i, hook in enumerate(config.verifier.collect):
        if hook.service not in services:
            raise TaskError(f"verifier.collect[{i}].service: the run group has no service {hook.service!r}")
    for i, artifact in enumerate(config.artifacts):
        service = (artifact.service or MAIN) if isinstance(artifact, ArtifactConfig) else MAIN
        if service not in services:
            raise TaskError(f"artifacts[{i}].service: the run group has no service {service!r}")


def _check_placeholders(config: TaskConfig, specs: tuple[ActorSpec, ...], params: Mapping[str, str]) -> None:
    """Every `${VAR}` the flow will substitute has a value in `params` or a default (4.1)."""
    values: list[tuple[str, str | None]] = []
    for spec in specs:
        values += [(f"actors.{spec.name}.env.{key}", value) for key, value in spec.env.items()]
        for server in spec.mcp_servers:
            where = f"actors.{spec.name}.mcp_servers.{server.name}"
            values += [(f"{where}.url", server.url), (f"{where}.command", server.command)]
            values += [(f"{where}.args[{i}]", arg) for i, arg in enumerate(server.args)]
            values += [(f"{where}.headers.{key}", value) for key, value in server.headers.items()]
    values += [(f"verifier.env.{key}", value) for key, value in config.verifier.env.items()]
    for where, value in values:
        if value is None:
            continue
        try:
            substitute(value, params)
        except KeyError as exc:
            raise TaskError(f"{where}: ${{{exc.args[0]}}} has no value in params and no default") from None


def _task_hash(root: Path, config: TaskConfig, specs: tuple[ActorSpec, ...], files: list[tuple[str, str]]) -> str:
    """sha256 over the merged task as canonical JSON and every file of the task (relative path, content hash)."""
    task = {
        "config": config.model_dump(mode="json"),
        "actors": [
            {
                "name": spec.name,
                "service": spec.service,
                "instruction": spec.instruction,
                "timeout_sec": spec.timeout_sec,
                "user": spec.user,
                "env": dict(spec.env),
                "workdir": spec.workdir,
                "mcp_servers": [server.model_dump(mode="json") for server in spec.mcp_servers],
                "skills_dir": spec.skills_dir,
                "skills": [skill.relative_to(root).as_posix() for skill in spec.skills],
                "trajectory": None if spec.trajectory is None else spec.trajectory.relative_to(root).as_posix(),
            }
            for spec in specs
        ],
    }
    digest = hashlib.sha256(json.dumps(task, sort_keys=True, separators=(",", ":")).encode())
    for relative, content in files:
        digest.update(f"\n{relative}\0{content}".encode())
    return digest.hexdigest()


def _files(root: Path) -> Iterator[tuple[str, str]]:
    def walk(directory: Path) -> Iterator[tuple[str, str]]:
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if entry.is_dir():
                    if entry.is_symlink():
                        yield path.relative_to(root).as_posix(), path.resolve().relative_to(root).as_posix() + "/"
                    else:
                        yield from walk(path)
                elif entry.is_file():
                    with path.open("rb") as f:
                        yield path.relative_to(root).as_posix(), hashlib.file_digest(f, "sha256").hexdigest()
                else:
                    raise TaskError(f"{path.relative_to(root)}: expected a regular task file")

    yield from walk(root)


def _script(root: Path, name: str) -> Path | None:
    path = _inside(root, f"tests/{name}.py", f"tests/{name}.py")
    return path if path.is_file() else None


def _inside(root: Path, relative: str, where: str) -> Path:
    try:
        return confined(root, relative)
    except ValueError as exc:
        raise TaskError(f"{where}: {exc}") from exc


def _validate[M: BaseModel](model: type[M], data: Any, where: str) -> M:
    """Harbor's validation; the message names each field and leaves out the input, which may hold a credential."""
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
        raise TaskError(
            "; ".join(f"{'.'.join(map(str, (where, *e['loc']) if where else e['loc']))}: {e['msg']}" for e in errors)
        ) from None


def _pick(table: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: table[key] for key in keys if key in table}


def _table(config: Mapping[str, Any], key: str) -> dict[str, Any]:
    value = config.get(key, {})
    if not isinstance(value, dict):
        raise TaskError(f"{key}: expected a table")
    return value
