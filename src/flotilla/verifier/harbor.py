"""The built-ins for a task without `collect.py` or `verify.py` (design 4.5).

Harbor's own collect and verify, copied into `flotilla.verifier.harbor_compat` and run on the open
environment, with `<out>` laid out as a Harbor trial directory: `artifacts/` and its `manifest.json`,
`verifier/reward.json` or `reward.txt`, and the test output.

Precondition: `definition.config` has its `${VAR}` placeholders bound by the caller -- the copied
collect and verify resolve `[verifier].env` from the host's environment, as Harbor did, so an
unbound one is refused here rather than read from the host.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath

from flotilla.compose.verifier import resolve_verifier_environment
from flotilla.models.harbor import (
    EnvironmentConfig,
    EnvironmentPaths,
    TaskPaths,
    VerifierCollectConfig,
    validate_output_path,
)
from flotilla.models.task import TaskDefinition
from flotilla.runtime.environment import Environment
from flotilla.verifier import Infra, Result
from flotilla.verifier.ctx import read_manifest
from flotilla.verifier.harbor_compat import (
    ArtifactHandler,
    RewardFileEmptyError,
    RewardFileNotFoundError,
    Trial,
    TrialPaths,
    Verifier,
    VerifierOutputParseError,
    copy_via_tar,
)

_logger = logging.getLogger("flotilla.verifier.harbor")


def _bound(where: str, env: Mapping[str, str]) -> None:
    """A `${VAR}` the copied code would resolve from the host must have been bound by the caller."""
    names = [name for name, value in env.items() if "${" in value]
    if names:
        raise ValueError(f"{where} has unbound ${{VAR}} placeholders {names}; bind them before grading")


def _trial(
    definition: TaskDefinition, environment: Environment, *, environment_config: EnvironmentConfig | None = None
) -> Trial:
    config = environment_config or definition.config.environment
    _bound("[environment].env", config.env)
    return Trial(environment, config)


async def _hooks(trial: Trial, hooks: Sequence[VerifierCollectConfig]) -> None:
    """Harbor's best effort: a hook that fails is logged and skipped."""
    for hook in hooks:
        try:
            result = await trial.exec(
                hook.command, service=hook.service, timeout_sec=int(hook.timeout_sec), user=hook.user
            )
        except Exception as exc:
            _logger.warning("collect hook in %r failed, %r: %s", hook.service, hook.command, exc)
            continue
        if result.return_code != 0:
            _logger.warning(
                "collect hook in %r exited %s, %r: %s", hook.service, result.return_code, hook.command, result.stderr
            )


async def harbor_collect(definition: TaskDefinition, environment: Environment, out: Path) -> None:
    """Collect hooks and artifacts into `<out>/artifacts`, Actor services first.

    In `separate` mode the Actor services are terminated before the other services' hooks and
    artifacts, as Harbor stops `main` before its sidecars. `definition.config` must be bound.
    """
    task_config = definition.config
    paths = TrialPaths(out)
    paths.mkdir()
    trial = _trial(definition, environment)
    await trial.prepare()
    strict = not (definition.environment_mode == "shared" and definition.verify is None)
    handler = ArtifactHandler(artifacts=task_config.artifacts, logger=_logger, strict=strict)
    handler.begin_collection()
    source = str(EnvironmentPaths.ARTIFACTS_DIR)
    actors = {actor.service for actor in definition.actors}
    hooks = list(task_config.verifier.collect)
    await _hooks(trial, [hook for hook in hooks if hook.service in actors])
    await handler.download_artifacts(trial, paths.artifacts_dir, source_artifacts_dir=source, services=actors)
    if definition.environment_mode == "separate":
        for service in actors:
            await environment.service(service).terminate()
    others = [hook for hook in hooks if hook.service not in actors]
    sidecars = (handler.sidecar_services() | {hook.service for hook in others}) - actors
    if sidecars:
        await _hooks(trial, others)
        await handler.download_artifacts(trial, paths.artifacts_dir, source_artifacts_dir=source, services=sidecars)


async def _restore(trial: Trial, paths: TrialPaths, out: Path) -> None:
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
                await trial.empty_dirs([entry.source])
                await trial.upload_dir(copy, entry.source)
            elif copy.exists():
                await trial.ensure_dirs([PurePosixPath(entry.source).parent.as_posix()])
                await trial.upload_file(copy, entry.source)


async def harbor_verify(definition: TaskDefinition, environment: Environment, out: Path, *, timeout: float) -> Result:
    """Harbor's `test.sh` in `environment`'s `main`; in `separate` mode put the `ok` artifacts back first.

    `definition.config` must be bound: the copied verify resolves `[verifier].env` from the host.
    """
    task_config = definition.config
    _bound("[verifier].env", task_config.verifier.env)
    paths = TrialPaths(out)
    task_paths = TaskPaths(definition.path)
    separate = resolve_verifier_environment(task_config, task_paths)
    trial = _trial(definition, environment, environment_config=None if separate is None else separate.config)
    await trial.prepare()
    trial.user = task_config.verifier.user
    if separate is not None:
        await trial.empty_dirs([str(EnvironmentPaths.VERIFIER_DIR)])
        await _restore(trial, paths, out)
    verifier = Verifier(
        verifier=task_config.verifier,
        task_paths=task_paths,
        trial_paths=paths,
        trial=trial,
        logger=_logger,
        skip_tests_upload=separate is not None and separate.bundled_tests,
    )
    try:
        rewards = await asyncio.wait_for(verifier.verify(), timeout=timeout)
    except (RewardFileNotFoundError, RewardFileEmptyError, VerifierOutputParseError) as exc:
        raise Infra(str(exc)) from exc
    return Result(rewards=rewards)
