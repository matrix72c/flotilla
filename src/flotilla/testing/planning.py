"""Fixtures for planning a task directory without a registry: fake image configs and task trees.

`plan_task` reads one thing from outside the task directory -- each image's config blob. These
fakes supply it, so a test can plan a real task tree with no network and no Docker.
"""

from __future__ import annotations

import hashlib
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from flotilla.compose.model import Project
from flotilla.compose.paths import confined
from flotilla.compose.plan_task import EnvironmentResources, plan_task
from flotilla.compose.task import HarborTask, TaskError, load_environment
from flotilla.compose.verifier import resolve_verifier_environment
from flotilla.models.harbor import StepConfig, TaskConfig, TaskPaths
from flotilla.models.plan import TrialPlan
from flotilla.platform.base import Capabilities

DIGEST = "sha256:" + "ab" * 32
DIGEST2 = "sha256:" + "cd" * 32
#: Digest-pinned images for fixtures, the form a plan always carries.
APP = f"r.io/ns/app@{DIGEST}"
PEER = f"r.io/ns/peer@{DIGEST2}"


def pin(image: str) -> str:
    """The pinned form `FakeConfigs` maps an image to: a digest hashed from the reference.

    Distinct tags stay distinct the way they would on a real registry, while one reference
    always maps to one digest.
    """
    if "@" in image:
        return image
    name, _, tag = image.rpartition(":")
    if "/" in tag:  # no tag given; the registry reads the implicit `latest`
        name, tag = image, "latest"
    return f"{name}@sha256:{hashlib.sha256(f'{name}:{tag}'.encode()).hexdigest()}"


class FakeConfigs:
    """Image configs by digest, read-only like the real registry client, counting its reads.

    A reference that already names a digest passes through; anything else is pinned by
    `pin`, so a fixture can name a tag the way a task does and still get a plan pinned to a
    digest.
    """

    def __init__(self, *, user: str = "0:0", overrides: Mapping[str, Mapping[str, Any]] = {}) -> None:
        self.user = user
        self.overrides = dict(overrides)
        self.reads: list[str] = []

    def resolve(self, image: str) -> tuple[str, Mapping[str, Any]]:
        self.reads.append(image)
        if image in self.overrides:
            return image, self.overrides[image]
        return pin(image), {"Cmd": ["/bin/bash"], "WorkingDir": "/app", "User": self.user}

    def close(self) -> None:
        """Holds nothing to release."""


def _caps() -> Capabilities:
    return Capabilities(
        max_label_value_len=63,
        list_visibility_s=30.0,
        max_ttl_seconds=21600,
        link=True,
        link_udp=True,
        link_max_members=10,
        external_forms=frozenset({"none", "allowlist", "any"}),
        shared_volume=True,
        privileged=False,
        devices=frozenset(),
    )


def _task(root: Path, name: str, *, toml: str = "", compose: str | None = None, **files: str) -> Path:
    path = root / name
    (path / "environment").mkdir(parents=True)
    (path / "task.toml").write_text(f'[task]\nname = "ds/{name}"\n{toml}')
    if compose is not None:
        (path / "environment" / "docker-compose.yaml").write_text(compose)
    for rel, text in files.items():
        target = path / "environment" / rel.replace("__", "/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return path


POLICY = EnvironmentResources(cpus=1, memory_mb=2048)


def plan(
    task: HarborTask,
    *,
    configs: Any = None,
    resources: EnvironmentResources | None = None,
    **kwargs: Any,
) -> TrialPlan:
    """Plan one already-read environment with the fakes above."""
    policy = resources or POLICY
    declared = {name: svc.resources for name, svc in task.project.services.items()}
    return plan_task(
        task, task.path, configs=configs or FakeConfigs(), resources=policy.for_services(declared), **kwargs
    )


def plan_project(project: Project, *, name: str = "t") -> TrialPlan:
    """Plan a normalized project with the fakes above: admission checks without a task tree."""
    return plan(HarborTask(name=name, path=Path("."), env_dir=Path("."), project=project, findings=()))


def task_environments(path: Path) -> list[HarborTask]:
    """A task directory's environments read on their own, `main` first, then each separate verifier's.

    A fixture for opening an environment outside a run; a run plans through `Flotilla.plan`.
    """
    try:
        raw = tomllib.loads(confined(path, "task.toml").read_text())
        raw.pop("schema_version", None)
        config = TaskConfig.model_validate(raw)
        definitions = [
            load_environment(
                path,
                TaskPaths(path).environment_dir,
                config.environment.model_dump(mode="json", exclude_unset=True),
                name=path.name,
            )
        ]
        steps: list[StepConfig | None] = list(config.steps or ()) or [None]
        for step in steps:
            definition = resolve_verifier_environment(config, TaskPaths(path), step)
            if definition is not None:
                definitions.append(
                    load_environment(
                        path,
                        definition.directory,
                        definition.config.model_dump(mode="json", exclude_unset=True),
                        name=path.name,
                    )
                )
        return definitions
    except TaskError:
        raise
    except (ValueError, OSError, RuntimeError) as exc:
        raise TaskError(f"Harbor environment definition: {exc}") from exc


def planned_task(path: Path, **kwargs: Any) -> dict[str, TrialPlan]:
    """Plan a task directory into one plan per role, in `main`, `verifier` order."""
    roles = task_environments(path)
    names = ["main"] if len(roles) == 1 else ["main", "verifier"]
    return {role: plan(task, **kwargs) for role, task in zip(names, roles, strict=True)}


def planned_environment(path: Path, **kwargs: Any) -> TrialPlan:
    """The main environment of `planned_task(path)`."""
    return planned_task(path, **kwargs)["main"]
