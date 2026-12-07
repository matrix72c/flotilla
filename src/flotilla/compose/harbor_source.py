"""Build-time Harbor environment selection; no training or scoring logic."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from pathlib import Path

from flotilla.compose.paths import confined
from flotilla.compose.task import HarborTask, TaskError, load_environment
from flotilla.compose.verifier import resolve_verifier_environment
from flotilla.models.harbor import StepConfig, TaskConfig, TaskPaths


def task_environments(
    path: Path,
    *,
    compose_environment: Mapping[str, str] | None = None,
) -> list[HarborTask]:
    """Resolve the main and separate verifier contexts: the mode inheritance and image precedence of 4.1."""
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
                compose_environment=compose_environment,
            )
        ]
        steps: list[StepConfig | None] = list(config.steps or ()) or [None]
        for step in steps:
            definition = resolve_verifier_environment(config, TaskPaths(path), step)
            if definition is None:
                continue
            definitions.append(
                load_environment(
                    path,
                    definition.directory,
                    definition.config.model_dump(mode="json", exclude_unset=True),
                    name=path.name,
                    compose_environment=compose_environment,
                )
            )
        return definitions
    except TaskError:
        raise
    except (ValueError, OSError, RuntimeError) as exc:
        raise TaskError(f"Harbor environment definition: {exc}") from exc
