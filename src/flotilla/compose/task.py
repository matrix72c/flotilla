"""Read a task directory: its `task.toml` and the Compose project under `environment/`."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from flotilla.compose import parse
from flotilla.compose.model import MAIN, Finding, Project, Service
from flotilla.compose.paths import confined
from flotilla.models.platform import (
    ANY_EXTERNAL,
    EnvironmentRequirements,
    ExternalPolicy,
    TpuRequest,
    cpu,
    memory,
)

TASK_FILE = "task.toml"
ENV_DIR = "environment"
COMPOSE_FILE = "docker-compose.yaml"
PUBLIC = "public"
NO_NETWORK = "no-network"
ALLOWLIST = "allowlist"
NETWORK_MODES = (PUBLIC, NO_NETWORK, ALLOWLIST)


class TaskError(ValueError):
    """Unreadable task directory (missing files, TOML / YAML syntax errors)."""


@dataclass(frozen=True)
class HarborTask:
    name: str  # `[task].name`, defaults to the directory name
    path: Path
    env_dir: Path
    project: Project
    findings: tuple[Finding, ...]  # `task.toml`-level findings, alongside `project.findings`
    #: `[environment]`'s egress while the group opens.
    external: ExternalPolicy = ANY_EXTERNAL


def find_tasks(roots: Iterable[Path]) -> Iterator[Path]:
    """Task directories under `roots`: dirs containing `task.toml`, not descended further; hidden dirs skipped."""

    def onerror(exc: OSError) -> None:
        raise exc

    for root in roots:
        if (root / TASK_FILE).is_file():
            yield root
            continue
        for current, dirs, files in os.walk(root, onerror=onerror):
            if TASK_FILE in files:
                dirs.clear()
                yield Path(current)
                continue
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))


def load_task(path: Path, *, compose_environment: Mapping[str, str] | None = None) -> HarborTask:
    try:
        return _load_task(path, compose_environment)
    except TaskError:
        raise
    except (ValueError, OSError, RuntimeError) as exc:
        raise TaskError(f"task input: {exc}") from exc


def _load_task(path: Path, compose_environment: Mapping[str, str] | None) -> HarborTask:
    try:
        config = tomllib.loads(confined(path, TASK_FILE).read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise TaskError(f"failed to read {TASK_FILE}: {exc}") from exc
    env_dir = confined(path, ENV_DIR)
    return load_environment(
        path,
        env_dir,
        _table(config, "environment"),
        name=_table(config, "task").get("name") or path.name,
        compose_environment=compose_environment,
    )


def load_environment(
    task_dir: Path,
    env_dir: Path,
    environment: Mapping[str, Any],
    *,
    name: str,
    compose_environment: Mapping[str, str] | None = None,
    implicit_main: bool = True,
) -> HarborTask:
    """Parse a concrete environment context without depending on Harbor's runtime."""
    if not env_dir.resolve().is_relative_to(task_dir.resolve()):
        raise TaskError("environment context escapes task directory")
    if not isinstance(name, str) or not name:
        raise TaskError("task.name must be a nonempty string")
    findings = _network_policies(environment)
    compose_path = confined(env_dir, COMPOSE_FILE)
    image = environment.get("docker_image")
    main_image = image if isinstance(image, str) and image else None
    main_build = main_image is None and (env_dir / "Dockerfile").is_file()
    project = parse.load_project(
        env_dir,
        files=(compose_path,) if compose_path.is_file() else (),
        environment=compose_environment or {},
        main_image=main_image,
        main_build=main_build,
        workdir=environment.get("workdir"),
        implicit_main=implicit_main,
    )
    tpu = environment.get("tpu")
    requirements = EnvironmentRequirements(
        storage_mb=environment.get("storage_mb"),
        gpus=environment.get("gpus") or None,
        gpu_types=tuple(environment.get("gpu_types") or ()),
        tpu=TpuRequest(**tpu) if tpu is not None else None,
        os=environment.get("os", "linux"),
    )
    if MAIN not in project.services and not project.rejected and requirements != EnvironmentRequirements():
        raise TaskError("environment resource requirements need a main service")
    # A separate verifier environment copied from `[environment]` carries its sizes, which apply to the
    # services it has; which names a table may use is the definition's and the flow's check.
    sizes = environment.get("services") or {}
    services = dict(project.services)
    if MAIN in services:
        declared = dict(services[MAIN].resources)
        try:
            if "cpus" in environment:
                declared["cpu"] = cpu(environment["cpus"])
            if "memory" in environment and "memory_mb" in environment:
                raise ValueError("use only one of memory or memory_mb")
            if "memory" in environment:
                declared["memory"] = memory(environment["memory"])
            if "memory_mb" in environment:
                declared["memory"] = memory(str(environment["memory_mb"]) + "Mi")
        except ValueError as exc:
            raise TaskError(f"task.toml environment resources: {exc}") from exc
        services[MAIN] = replace(services[MAIN], resources=declared, requirements=requirements)
    for name in sizes.keys() & services.keys():
        services[name] = _sized(services[name], sizes[name], f"environment.services.{name}")
    project = replace(project, services=services)
    return HarborTask(
        name=name,
        path=task_dir,
        env_dir=env_dir,
        project=project,
        findings=findings,
        external=_external(environment),
    )


def _sized(service: Service, size: Mapping[str, Any], where: str) -> Service:
    """`[environment.services.<name>]` over the service's Compose-declared size, field by field."""
    resources = dict(service.resources)
    try:
        if "cpus" in size:
            resources["cpu"] = cpu(size["cpus"])
        if "memory_mb" in size:
            resources["memory"] = memory(f"{size['memory_mb']}Mi")
    except ValueError as exc:
        raise TaskError(f"{where}: {exc}") from exc
    requirements = service.requirements
    if "storage_mb" in size:
        requirements = replace(requirements, storage_mb=size["storage_mb"])
    if "gpus" in size:
        requirements = replace(requirements, gpus=size["gpus"] or None)
    if "gpu_types" in size:
        requirements = replace(requirements, gpu_types=tuple(size["gpu_types"] or ()))
    if "tpu" in size:
        requirements = replace(requirements, tpu=None if size["tpu"] is None else TpuRequest(**size["tpu"]))
    return replace(service, resources=resources, requirements=requirements)


def _network_policies(environment: Mapping[str, Any]) -> tuple[Finding, ...]:
    mode = _network_mode(environment)
    if mode is not None and mode not in NETWORK_MODES:
        return (
            Finding(
                "task.toml:environment.network_mode",
                "reject",
                f"environment network mode {mode!r} is unsupported: {', '.join(NETWORK_MODES)}",
            ),
        )
    return ()


def _network_mode(table: Mapping[str, Any]) -> str | None:
    """network_mode set explicitly or via `allow_internet`; None when unset (the baseline is public)."""
    mode = table.get("network_mode")
    if isinstance(mode, str):
        return mode
    if "allowed_hosts" not in table and isinstance(table.get("allow_internet"), bool):
        return PUBLIC if table["allow_internet"] else NO_NETWORK
    return None


def _external(environment: Mapping[str, Any]) -> ExternalPolicy:
    """The egress a group opens with, from `[environment]`.

    `public` reaches whatever the deployment's platform allows, `no-network` nothing, and `allowlist` exactly the
    hosts and ranges the task names. Whether the platform can express the form is admission's to decide.
    """
    mode = _network_mode(environment) or PUBLIC
    hosts = environment.get("allowed_hosts") or []
    if mode == NO_NETWORK:
        return ExternalPolicy(mode="none")
    if mode == PUBLIC:
        if hosts:
            raise TaskError("task.toml environment.allowed_hosts needs network_mode = 'allowlist'")
        return ExternalPolicy(mode="any")
    return ExternalPolicy.allowlist(hosts)


def _table(config: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = config.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise TaskError(f"{key}: expected a table")
    return value
