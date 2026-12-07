"""A task as the protocol reads it: its Actors, its config, and the scripts that grade it."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from flotilla.models.harbor import MCPServerConfig, TaskConfig

EnvironmentMode = Literal["shared", "separate"]


@dataclass(frozen=True)
class ActorSpec:
    """One Actor: a role that runs one agent process in one service.

    A Harbor task without `[[actors]]` has one, named `main`, in service `main`. As loaded,
    `env` and the MCP servers still carry `${VAR}` and `user` is as written; the harness gets
    a copy with placeholders substituted and `user` resolved to `uid:gid`.
    """

    name: str
    service: str
    instruction: str  # the instruction text
    timeout_sec: float | None  # timeout_multiplier applied; None: no limit
    user: str | None  # `uid[:gid]` or a user name; None: the service's own identity
    env: Mapping[str, str] = field(default_factory=dict)
    workdir: str | None = None
    mcp_servers: tuple[MCPServerConfig, ...] = ()
    skills_dir: str | None = None
    skills: tuple[Path, ...] = ()  # directories in the task, uploaded into skills_dir before start
    #: The Actor's initial conversation context (trajectory replay), a file in the task. A Harbor task's
    #: root `trajectory.json` is its `main` Actor's; an `[[actors]]` entry names its own with `trajectory`.
    trajectory: Path | None = None


@dataclass(frozen=True)
class TaskDefinition:
    """A task after the run config and the timeout multiplier, ready to plan.

    `config` is the task's `task.toml` as `flotilla.models.harbor` reads it, without `[[actors]]`:
    the verifier, collect hooks, artifacts, phase network policies and environment are read from it.
    A script path that is None means
    the built-in: Harbor's collect hooks and artifacts for `collect`, Harbor's `test.sh` for
    `verify`, nothing for `setup`. `harbor_form` is True for a task without `[[actors]]`, whose
    Compose input is read over Harbor's implicit `main` service.
    """

    path: Path
    config: TaskConfig
    actors: tuple[ActorSpec, ...]
    environment_mode: EnvironmentMode
    setup: Path | None
    collect: Path | None
    verify: Path | None
    task_hash: str
    run_config: Mapping[str, Any] = field(default_factory=dict)  # what the run config wrote over the task
    timeout_multiplier: float | None = None
    harbor_form: bool = False
