"""The built-ins for a task without `collect.py` or `verify.py`: Harbor's own code (design 4.5).

Both borrow the open environment as a Harbor environment and call Harbor 0.26's
`ArtifactHandler` and `Verifier` on it, with `<out>` laid out as a Harbor trial directory.

Precondition: `definition.config` has its `${VAR}` placeholders bound by the caller. Harbor resolves
placeholders from `os.environ`, so an unbound one is refused rather than read from the host.
"""

from __future__ import annotations

import asyncio
import logging
import math
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import cast

from harbor.environments.base import ExecResult
from harbor.environments.tar_transfer import copy_via_tar
from harbor.models.task.config import EnvironmentConfig, VerifierCollectConfig
from harbor.models.task.file_filter import TaskFileFilter
from harbor.models.task.paths import TaskPaths
from harbor.models.task.task import Task
from harbor.models.task.verifier_mode import resolve_verifier_environment_definition
from harbor.models.trial.config import VerifierConfig as TrialVerifierConfig
from harbor.models.trial.paths import EnvironmentPaths, TrialPaths
from harbor.trial.artifact_handler import ArtifactHandler
from harbor.utils.path_safety import validate_output_path
from harbor.verifier.factory import VerifierFactory
from harbor.verifier.verifier import RewardFileEmptyError, RewardFileNotFoundError, VerifierOutputParseError
from pydantic import ValidationError

from flotilla.config import PlatformConfig
from flotilla.integrations.harbor import FlotillaEnvironment
from flotilla.models.task import TaskDefinition
from flotilla.runtime.environment import Environment
from flotilla.verifier import Infra, Result
from flotilla.verifier.ctx import read_manifest

_logger = logging.getLogger("flotilla.verifier.harbor")


class _View(FlotillaEnvironment):
    """A borrowed handle as Harbor sees it, plus the command timeout Harbor's verifier leaves to the environment."""

    exec_timeout: float | None = None

    async def service_exec(
        self,
        command: str,
        *,
        service: str | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        if timeout_sec is None and self.exec_timeout is not None:
            timeout_sec = math.ceil(self.exec_timeout)
        return await super().service_exec(
            command, service=service, cwd=cwd, env=env, timeout_sec=timeout_sec, user=user
        )


class _Loaded:
    """What Harbor's `Verifier` reads of a `Task`, taken from the loaded definition rather than the directory."""

    def __init__(self, definition: TaskDefinition) -> None:
        self.config = definition.config
        self.paths = TaskPaths(definition.path)
        self.file_filter = TaskFileFilter(definition.path)


def _bound(where: str, env: Mapping[str, str]) -> None:
    """Harbor would resolve a `${VAR}` from the host's environment; the caller must have bound it."""
    names = [name for name, value in env.items() if "${" in value]
    if names:
        raise ValueError(f"{where} has unbound ${{VAR}} placeholders {names}; bind them before grading")


def _view(
    definition: TaskDefinition,
    environment: Environment,
    config: PlatformConfig,
    out: Path,
    session_id: str,
    *,
    directory: Path | None = None,
    environment_config: EnvironmentConfig | None = None,
) -> _View:
    environment_config = environment_config or definition.config.environment
    _bound("[environment].env", environment_config.env)
    return cast(
        _View,
        _View.view(
            environment,
            cfg=config,
            environment_dir=directory or definition.path / "environment",
            environment_name=definition.path.name,
            session_id=session_id,
            trial_paths=TrialPaths(out),
            task_env_config=environment_config,
        ),
    )


async def _hooks(view: _View, hooks: Sequence[VerifierCollectConfig]) -> None:
    """Harbor's best effort: a hook that fails is logged and skipped."""
    for hook in hooks:
        try:
            result = await view.service_exec(
                hook.command, service=hook.service, timeout_sec=int(hook.timeout_sec), user=hook.user
            )
        except Exception as exc:
            _logger.warning("collect hook in %r failed, %r: %s", hook.service, hook.command, exc)
            continue
        if result.return_code != 0:
            _logger.warning(
                "collect hook in %r exited %s, %r: %s", hook.service, result.return_code, hook.command, result.stderr
            )


async def harbor_collect(
    definition: TaskDefinition, environment: Environment, out: Path, *, config: PlatformConfig
) -> None:
    """Collect hooks and artifacts into `<out>/artifacts`, Actor services first.

    In `separate` mode the Actor services are terminated before the other services' hooks and
    artifacts, as Harbor stops `main` before its sidecars. `definition.config` must be bound.
    """
    task_config = definition.config
    paths = TrialPaths(out)
    paths.mkdir()
    view = _view(definition, environment, config, out, "collect")
    await view.start()
    handler = ArtifactHandler(artifacts=task_config.artifacts, logger=_logger)
    handler.begin_collection()
    source = EnvironmentPaths.for_os(view.os).artifacts_dir
    actors = {actor.service for actor in definition.actors}
    hooks = list(task_config.verifier.collect)
    await _hooks(view, [hook for hook in hooks if hook.service in actors])
    await handler.download_artifacts(view, paths.artifacts_dir, source_artifacts_dir=source, services=actors)
    if definition.environment_mode == "separate":
        for service in actors:
            await environment.service(service).terminate()
    others = [hook for hook in hooks if hook.service not in actors]
    sidecars = (handler.sidecar_services() | {hook.service for hook in others}) - actors
    if sidecars:
        await _hooks(view, others)
        await handler.download_artifacts(view, paths.artifacts_dir, source_artifacts_dir=source, services=sidecars)


async def _restore(view: _View, paths: TrialPaths, out: Path) -> None:
    """Put the manifest's `ok` entries back at their original source, and nothing else."""
    root = paths.artifacts_dir
    if root.is_symlink():
        raise Infra("artifacts directory is a symlink")
    for entry in read_manifest(root):
        if entry.status != "ok":
            continue
        dest = Path(entry.destination)
        source = PurePosixPath(entry.source)
        if not source.name or ".." in source.parts:
            raise Infra(f"invalid artifact source: {entry.source!r}")
        if dest.parts[:1] != ("artifacts",) or len(dest.parts) < 2 or dest.parts[1] == "manifest.json":
            raise Infra(f"invalid artifact destination: {entry.destination!r}")
        host = out / dest
        try:
            validate_output_path(host, root)
        except ValueError as exc:
            raise Infra(f"invalid artifact destination: {entry.destination!r}") from exc
        if not (host.is_dir() if entry.type == "directory" else host.is_file()):
            raise Infra(f"saved artifact is missing or has the wrong type: {entry.destination!r}")
        with tempfile.TemporaryDirectory(dir=out) as staging:
            refused = await asyncio.to_thread(copy_via_tar, host, Path(staging))
            if refused:
                _logger.warning("skipped %d unsafe entries in artifact %s, e.g. %s", len(refused), host, refused[0])
            copy = Path(staging) / host.name
            if copy.is_dir():
                await view.empty_dirs([entry.source], chmod=True)
                await view.upload_dir(source_dir=copy, target_dir=entry.source)
            elif copy.exists():
                await view.ensure_dirs([PurePosixPath(entry.source).parent.as_posix()], chmod=True)
                await view.upload_file(source_path=copy, target_path=entry.source)


async def harbor_verify(
    definition: TaskDefinition, environment: Environment, out: Path, *, config: PlatformConfig, timeout: float
) -> Result:
    """Harbor's `test.sh` in `environment`'s `main`; in `separate` mode put the `ok` artifacts back first.

    `definition.config` must be bound: Harbor resolves `[verifier].env` placeholders from the host.
    """
    task_config = definition.config
    _bound("[verifier].env", task_config.verifier.env)
    paths = TrialPaths(out)
    task = _Loaded(definition)
    separate = resolve_verifier_environment_definition(task_config, task.paths)
    if separate is None:
        view = _view(definition, environment, config, out, "verify")
    else:
        view = _view(
            definition,
            environment,
            config,
            out,
            "verify",
            directory=separate.directory,
            environment_config=separate.config,
        )
    await view.start()
    user = task_config.verifier.user
    if separate is not None:
        with view.with_default_user(user):
            await view.empty_dirs([EnvironmentPaths.for_os(view.os).verifier_dir], chmod=True)
            await _restore(view, paths, out)
    view.exec_timeout = timeout
    verifier = VerifierFactory.create_verifier_from_config(
        TrialVerifierConfig(),
        task=cast(Task, task),
        trial_paths=paths,
        environment=view,
        logger=_logger,
        skip_tests_upload=separate is not None and separate.bundled_tests,
    )
    try:
        with view.with_default_user(user):
            result = await asyncio.wait_for(verifier.verify(), timeout=timeout)
    except (RewardFileNotFoundError, RewardFileEmptyError, VerifierOutputParseError, ValidationError) as exc:
        raise Infra(str(exc)) from exc
    if result.rewards is None:
        raise Infra("verifier did not return rewards")
    return Result(rewards=result.rewards)
