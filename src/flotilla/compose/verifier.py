"""Which environment a task's grading runs in (design 4.1): the mode it declares, and the image it runs.

Derived from Harbor (https://github.com/laude-institute/harbor), Apache License 2.0, version 0.26.0,
modified: Harbor's `models/task/verifier_mode.py`, reduced to the single-step task Flotilla runs.
The license text is in `LICENSES/harbor-Apache-2.0.txt`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from flotilla.models.harbor import (
    EnvironmentConfig,
    StepConfig,
    TaskConfig,
    TaskFileFilter,
    TaskPaths,
    VerifierConfig,
    VerifierEnvironmentMode,
)


def _declared_mode(verifier: VerifierConfig) -> VerifierEnvironmentMode | None:
    """The mode declared here, a separate environment implying one, or None when unset."""
    if verifier.environment_mode is not None:
        return verifier.environment_mode
    if verifier.environment is not None:
        return VerifierEnvironmentMode.SEPARATE
    return None


def verifier_environment_mode(task_config: TaskConfig) -> VerifierEnvironmentMode:
    return _declared_mode(task_config.verifier) or VerifierEnvironmentMode.SHARED


def _step_mode(task_config: TaskConfig, step: StepConfig) -> VerifierEnvironmentMode:
    return _declared_mode(step.verifier) or verifier_environment_mode(task_config)


def _effective_environment(task_config: TaskConfig, step: StepConfig | None) -> EnvironmentConfig | None:
    """The verifier's environment definition, or None when it grades in the agent's environment."""
    mode = verifier_environment_mode(task_config) if step is None else _step_mode(task_config, step)
    if mode != VerifierEnvironmentMode.SEPARATE:
        return None
    if step is not None and step.verifier.environment is not None:
        return step.verifier.environment
    if task_config.verifier.environment is not None:
        return task_config.verifier.environment
    return task_config.environment.model_copy(deep=True)


@dataclass(frozen=True)
class VerifierEnvironment:
    """The environment the verifier runs in: its config, its directory, and whether it carries the tests."""

    config: EnvironmentConfig
    directory: Path
    bundled_tests: bool


def resolve_verifier_environment(
    task_config: TaskConfig, paths: TaskPaths, step: StepConfig | None = None
) -> VerifierEnvironment | None:
    """Image precedence: the declared image, else a Dockerfile or Compose file under the tests, else the task's."""
    config = _effective_environment(task_config, step)
    if config is None:
        return None
    file_filter = TaskFileFilter(paths.task_dir)
    candidates: list[tuple[EnvironmentConfig | None, Path]] = []
    if step is not None:
        candidates.append((step.verifier.environment, paths.step_tests_dir(step.name)))
    candidates.append((task_config.verifier.environment, paths.tests_dir))
    for environment, directory in candidates:
        paths.validate_input_tree(directory, exclude=file_filter.is_excluded)
        if environment is not None and environment.docker_image:
            return VerifierEnvironment(
                config.model_copy(update={"docker_image": environment.docker_image}), directory, True
            )
        if any((directory / name).is_file() for name in ("Dockerfile", "docker-compose.yaml")):
            paths.validate_input_tree(directory)
            return VerifierEnvironment(config.model_copy(update={"docker_image": None}), directory, True)
    paths.validate_input_tree(paths.environment_dir)
    return VerifierEnvironment(
        config.model_copy(
            update={
                "docker_image": task_config.environment.docker_image,
                "os": config.os if "os" in config.model_fields_set else task_config.environment.os,
            }
        ),
        paths.environment_dir,
        False,
    )
