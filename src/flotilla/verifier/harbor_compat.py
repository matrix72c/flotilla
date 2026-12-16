"""Harbor's built-in collect and verify (design 4.5), running on Flotilla's environment handle.

Derived from Harbor (https://github.com/laude-institute/harbor), Apache License 2.0, version 0.26.0,
modified: Harbor's `trial/artifact_handler.py`, `verifier/verifier.py`, `models/task/artifacts.py`,
`models/task/file_filter.py`, `environments/tar_transfer.py`, `environments/base.py` (directory
helpers) and `models/trial/paths.py`, which take a Harbor environment; here they take a `Trial`,
which is Flotilla's `Environment` addressed the way they need -- a command as a shell string, files
by container path, a service by name. The license text is in `LICENSES/harbor-Apache-2.0.txt`.

What stays Harbor's own: an artifact is collected from one service into `<out>/artifacts` by its
source path (or its declared destination), the collection records every attempt
in `artifacts/manifest.json`, and grading uploads a task's `tests/` under `.harborignore`, runs
`test.sh` there as `/tests`, and reads `/logs/verifier/reward.{json,txt}`.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shlex
import tarfile
import tempfile
from collections.abc import Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal

from flotilla.models.harbor import (
    MAIN_SERVICE_NAME,
    ArtifactConfig,
    ArtifactManifestEntry,
    EnvironmentConfig,
    EnvironmentPaths,
    TaskFileFilter,
    TaskPaths,
    VerifierConfig,
    selected_directory,
)
from flotilla.runtime.environment import Environment, Service
from flotilla.verifier import Infra

_MANIFEST_FILENAME = "manifest.json"
_WINDOWS_DRIVE_PATTERN = re.compile(r"^[A-Za-z]:[/\\]")
_TEMPLATE_PATTERN = re.compile(r"\$\{([^}:]+)(?::-(.*))?\}")
#: The static BusyBox each unit carries; `id` answers who a name runs as inside that unit's image.
BUSYBOX = "/.flotilla/bin/busybox"


class RewardFileNotFoundError(FileNotFoundError):
    pass


class RewardFileEmptyError(Exception):
    pass


class VerifierOutputParseError(Exception):
    pass


class ExecResult:
    def __init__(self, *, stdout: str = "", stderr: str = "", return_code: int = 0) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.return_code = return_code


@dataclass(frozen=True)
class TrialPaths:
    """`<out>` laid out as a Harbor trial directory: what the built-ins write and read."""

    trial_dir: Path

    def mkdir(self) -> None:
        for directory in (self.agent_dir, self.verifier_dir, self.artifacts_dir):
            directory.mkdir(parents=True, exist_ok=True)

    @property
    def agent_dir(self) -> Path:
        return self.trial_dir / "agent"

    @property
    def verifier_dir(self) -> Path:
        return self.trial_dir / "verifier"

    @property
    def artifacts_dir(self) -> Path:
        return self.trial_dir / "artifacts"

    @property
    def test_stdout_path(self) -> Path:
        return self.verifier_dir / "test-stdout.txt"

    @property
    def reward_text_path(self) -> Path:
        return self.verifier_dir / "reward.txt"

    @property
    def reward_json_path(self) -> Path:
        return self.verifier_dir / "reward.json"

    @property
    def artifacts_manifest_path(self) -> Path:
        return self.artifacts_dir / _MANIFEST_FILENAME


class Trial:
    """One open environment as the built-in collect and verify use it.

    `user` is the identity a command runs as when it names none: `[verifier].user` for verify.
    Sandbox paths are not host mounts, so every output is downloaded from the sandbox.
    """

    def __init__(self, environment: Environment, environment_config: EnvironmentConfig) -> None:
        self.environment = environment
        self.environment_config = environment_config
        self.os = environment_config.os
        self.user: str | int | None = None
        self._identities: dict[str, tuple[int, int]] = {}

    def service(self, name: str | None) -> Service:
        return self.environment.agent if main_service(name) else self.environment.service(str(name))

    async def identity(self, user: str | int | None, service: str | None) -> tuple[int | None, int | None]:
        """The `uid:gid` a command runs as: a `uid:gid` pair as written, else looked up in the service itself."""
        user = self.user if user is None else user
        if user is None:
            return None, None
        name = str(user)
        if name not in self._identities:
            parts = name.split(":")
            if len(parts) == 2 and all(part.isdecimal() for part in parts):
                self._identities[name] = (int(parts[0]), int(parts[1]))
            else:
                values = []
                for flag in ("-u", "-g"):
                    result = await self.service(service).exec([BUSYBOX, "id", flag, name])
                    if result.exit_code or not result.stdout.strip().isdigit():
                        raise ValueError(f"cannot resolve execution identity {name!r}")
                    values.append(int(result.stdout.strip()))
                self._identities[name] = (values[0], values[1])
        return self._identities[name]

    async def exec(
        self,
        command: str,
        *,
        service: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: float | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        uid, gid = await self.identity(user, service)
        result = await self.service(service).shell(
            command, shell="/bin/bash", env=env, timeout=timeout_sec, uid=uid, gid=gid
        )
        if result.timed_out:
            raise TimeoutError("Harbor command exceeded its execution timeout")
        return ExecResult(
            stdout=result.stdout.decode(errors="replace"),
            stderr=result.stderr.decode(errors="replace"),
            return_code=result.exit_code,
        )

    async def ensure_dirs(self, dirs: Sequence[str], *, chmod: bool = True) -> None:
        if not dirs:
            return
        quoted = " ".join(shlex.quote(directory) for directory in dirs)
        suffix = f" && chmod 777 {quoted}" if chmod else ""
        await self.exec(f"mkdir -p {quoted}{suffix}", user="root" if chmod else None)

    async def empty_dirs(self, dirs: Sequence[str], *, chmod: bool = True) -> None:
        if not dirs:
            return
        commands = []
        for directory in dirs:
            quoted = shlex.quote(directory)
            commands.extend(
                [
                    f"if [ -L {quoted} ] || {{ [ -e {quoted} ] && [ ! -d {quoted} ]; }}; then rm -rf {quoted}; fi",
                    f"mkdir -p {quoted}",
                    f"find {quoted} -mindepth 1 -maxdepth 1 -exec rm -rf -- {{}} +",
                ]
            )
            if chmod:
                commands.append(f"chmod 777 {quoted}")
        await self.exec(" && ".join(commands), user="root")

    async def prepare(self) -> None:
        """Create the log directories Harbor's environment would have mounted before either built-in runs."""
        directories = [
            str(EnvironmentPaths.AGENT_DIR),
            str(EnvironmentPaths.USER_AGENT_DIR),
            str(EnvironmentPaths.VERIFIER_DIR),
            str(EnvironmentPaths.ARTIFACTS_DIR),
        ]
        for argv in ([BUSYBOX, "mkdir", "-p", *directories], [BUSYBOX, "chmod", "777", *directories]):
            result = await self.service(None).exec(argv)
            if result.exit_code != 0 or result.timed_out:
                raise RuntimeError("failed to initialize Harbor log directories")

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        await self.service(None).upload_file(source_path, target_path)

    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        await self.service(None).upload_dir(source_dir, target_dir)

    async def download_file(self, source_path: str, target_path: Path | str, *, service: str | None = None) -> None:
        await self.service(service).download_file(source_path, target_path)

    async def download_dir(
        self, source_dir: str, target_dir: Path | str, *, service: str | None = None, exclude: Sequence[str] = ()
    ) -> None:
        await self.service(service).download_dir(source_dir, target_dir, exclude=exclude)

    async def service_is_dir(self, path: str, *, service: str | None = None, user: str | int | None = None) -> bool:
        uid, gid = await self.identity(user, service)
        result = await self.service(service).shell(f"test -d {shlex.quote(path)}", timeout=10, uid=uid, gid=gid)
        return result.exit_code == 0


def main_service(name: str | None) -> bool:
    return name is None or name == MAIN_SERVICE_NAME


# --- tar transfers -------------------------------------------------------------------------


def tar_pack_succeeded(
    return_code: int | None, *, stdout: str | None = None, stderr: str | None = None, logger: logging.Logger
) -> bool:
    """Success, or GNU tar's exit 1 for a file that changed while it was read."""
    if return_code == 0:
        return True
    lines = [line.strip() for output in (stdout, stderr) for line in (output or "").splitlines() if line.strip()]
    accepted = return_code == 1 and bool(lines) and all(line.endswith("file changed as we read it") for line in lines)
    if accepted:
        logger.warning("tar reported files changed while packing; the archive may be incomplete: %s", "; ".join(lines))
    return accepted


def transfer_tar_filter(member: tarfile.TarInfo, dest_path: str) -> tarfile.TarInfo | None:
    """`tarfile.data_filter`, except that FIFOs and device nodes are skipped rather than fatal."""
    if member.isdev():
        return None
    return tarfile.data_filter(member, dest_path)


def extract_dir(fileobj: BinaryIO, target_dir: Path | str) -> list[str]:
    """Extract a tar stream, refusing unsafe members one by one; returns why they were refused."""
    target = Path(target_dir)
    target.mkdir(parents=True, exist_ok=True)
    refused: list[str] = []
    with tarfile.open(fileobj=fileobj, mode="r:*") as tar:
        for member in tar:
            try:
                tar.extract(member, target, filter="data")
            except tarfile.FilterError as error:
                refused.append(str(error))
    return refused


def copy_via_tar(source: Path, target_dir: Path) -> list[str]:
    """Copy a file or directory into `target_dir` through a tar archive, keeping in-tree links."""
    is_dir = source.is_dir() and not source.is_symlink()
    with tempfile.TemporaryFile() as fileobj:
        with tarfile.open(fileobj=fileobj, mode="w") as tar:
            tar.add(source, arcname="." if is_dir else source.name)
        fileobj.seek(0)
        return extract_dir(fileobj, target_dir / source.name if is_dir else target_dir)


# --- artifacts -----------------------------------------------------------------------------


def effective_artifact_service(artifact: ArtifactConfig) -> str:
    return artifact.service or MAIN_SERVICE_NAME


def is_convention_entry(artifact: ArtifactConfig, convention_source: str) -> bool:
    """Whether the entry is the main service's conventional publish directory."""
    return (
        artifact.source.rstrip("/") == convention_source.rstrip("/")
        and effective_artifact_service(artifact) == MAIN_SERVICE_NAME
    )


def _normalize(entries: Sequence[str | ArtifactConfig]) -> list[ArtifactConfig]:
    return [ArtifactConfig(source=entry) if isinstance(entry, str) else entry for entry in entries]


def with_convention_entry(entries: Sequence[str | ArtifactConfig], *, convention_source: str) -> list[ArtifactConfig]:
    """Normalize entries and prepend the implicit convention entry unless one declares it already."""
    normalized = _normalize(entries)
    if not any(is_convention_entry(artifact, convention_source) for artifact in normalized):
        normalized.insert(0, ArtifactConfig(source=convention_source))
    return normalized


def sidecar_services(entries: Sequence[str | ArtifactConfig]) -> set[str]:
    """Names of the non-main services artifact entries name."""
    return {
        effective_artifact_service(artifact)
        for artifact in _normalize(entries)
        if effective_artifact_service(artifact) != MAIN_SERVICE_NAME
    }


def source_relative_path(source: str) -> PurePosixPath:
    """A container source path as its host path under the artifacts directory."""
    parts = [part for part in PurePosixPath(source).parts if part not in ("", "/", "..")]
    return PurePosixPath(*parts) if parts else PurePosixPath(".")


def source_host_path(artifacts_dir: Path, source: str) -> Path:
    """Join a container source path beneath a host artifacts directory."""
    relative = source_relative_path(source)
    if _WINDOWS_DRIVE_PATTERN.match(source) is None:
        return artifacts_dir.joinpath(*relative.parts)
    parts = [part for part in PurePosixPath(source.replace("\\", "/")).parts if part not in ("", "/", "..")]
    parts[0] = parts[0][:-1].upper()
    return artifacts_dir.joinpath(*parts)


def artifact_is_covered_by(prior: ArtifactConfig, artifact: ArtifactConfig) -> bool:
    """Whether a prior entry already covers this source at the same relative output path."""
    if effective_artifact_service(prior) != effective_artifact_service(artifact):
        return False
    prior_source = PurePosixPath(prior.source)
    source = PurePosixPath(artifact.source)
    if not source.is_relative_to(prior_source):
        return False
    prior_output = source_relative_path(prior.destination or prior.source)
    output = source_relative_path(artifact.destination or artifact.source)
    if source == prior_source and output == prior_output:
        return prior.exclude == artifact.exclude
    return not prior.exclude and output == prior_output / source.relative_to(prior_source)


def artifact_host_path(artifacts_dir: Path, artifact: ArtifactConfig) -> Path:
    """An entry's canonical host location: its destination, else its source mirrored under `artifacts/`."""
    if artifact.destination:
        parts = [part for part in PurePosixPath(artifact.destination).parts if part not in ("", "/", "..")]
        return artifacts_dir / (Path(*parts) if parts else Path("."))
    return source_host_path(artifacts_dir, artifact.source)


class ArtifactHandler:
    """Collects artifacts from a trial's services into `<out>/artifacts`, one manifest entry per attempt."""

    def __init__(self, *, artifacts: Sequence[str | ArtifactConfig], logger: logging.Logger, strict: bool) -> None:
        self.artifacts = list(artifacts)
        self.strict = strict
        self.logger = logger
        self._claimed_targets: list[tuple[Path, ArtifactConfig]] = []

    def begin_collection(self) -> None:
        self._claimed_targets.clear()

    def sidecar_services(self, artifacts: Sequence[str | ArtifactConfig] | None = None) -> set[str]:
        return sidecar_services([*self.artifacts, *(artifacts or [])])

    async def download_artifacts(
        self, trial: Trial, artifacts_dir: Path, *, source_artifacts_dir: str, services: Collection[str] | None = None
    ) -> None:
        """Download only from `services` when given; the manifest accumulates across calls."""
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        entries: list[ArtifactManifestEntry] = []
        for artifact in with_convention_entry(self.artifacts, convention_source=source_artifacts_dir):
            if services is not None and effective_artifact_service(artifact) not in services:
                continue
            entries.append(
                await self._download_artifact(
                    trial=trial,
                    artifacts_dir=artifacts_dir,
                    artifact=artifact,
                    convention_source=source_artifacts_dir,
                )
            )
        self._write_manifest(artifacts_dir, entries)

    async def _download_artifact(
        self, *, trial: Trial, artifacts_dir: Path, artifact: ArtifactConfig, convention_source: str
    ) -> ArtifactManifestEntry:
        source = artifact.source
        service = effective_artifact_service(artifact)
        target = artifact_host_path(artifacts_dir, artifact)
        manifest_destination = self._manifest_destination(artifacts_dir, target)
        # Every service shares one flat host directory, so a later entry mapping to the same place is skipped.
        prior = self._find_conflicting_claim(target, artifact)
        if prior is not None:
            artifact_type: Literal["file", "directory"] = "file" if PurePosixPath(source).suffix else "directory"
            if not artifact_is_covered_by(prior, artifact):
                self.logger.warning(
                    "Artifact collision: source %r (service %r) maps to host path %s, which overlaps content "
                    "already claimed by source %r (service %r); keeping the first and skipping this one.",
                    source,
                    service,
                    target,
                    prior.source,
                    effective_artifact_service(prior),
                )
            return ArtifactManifestEntry(
                source=source,
                destination=manifest_destination,
                type=artifact_type,
                status="skipped",
                service=artifact.service,
                exclude=list(artifact.exclude) if artifact_type == "directory" else [],
            )
        self._claimed_targets.append((target, artifact))

        try:
            if self.strict:
                found = await trial.service(artifact.service).stat(source, follow=True)
                if found is None:
                    return ArtifactManifestEntry(
                        source=source,
                        destination=manifest_destination,
                        type="file",
                        status="failed",
                        service=artifact.service,
                        exclude=[],
                    )
                is_dir = found.kind == "dir"
            else:
                is_dir = not Path(source).suffix
                with suppress(Exception):
                    is_dir = await trial.service_is_dir(source, service=artifact.service, user="root")
            if is_dir:
                target.mkdir(parents=True, exist_ok=True)
                await trial.download_dir(source, target, service=artifact.service, exclude=tuple(artifact.exclude))
                artifact_type = "directory"
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                await trial.download_file(source, target, service=artifact.service)
                artifact_type = "file"
            return ArtifactManifestEntry(
                source=source,
                destination=manifest_destination,
                type=artifact_type,
                status="ok",
                service=artifact.service,
                exclude=list(artifact.exclude) if is_dir else [],
            )
        except Exception as exc:
            if self.strict:
                raise Infra(f"cannot collect artifact {source!r}: {type(exc).__name__}", retryable=True) from exc
            self.logger.debug(
                "Failed to download artifact '%s' from service '%s' (best-effort)", source, service, exc_info=True
            )
            return ArtifactManifestEntry(
                source=source,
                destination=manifest_destination,
                type="directory" if is_dir else "file",
                status="failed",
                service=artifact.service,
                exclude=list(artifact.exclude) if is_dir else [],
            )

    def _find_conflicting_claim(self, target: Path, artifact: ArtifactConfig) -> ArtifactConfig | None:
        for claimed_target, claimed_artifact in self._claimed_targets:
            if claimed_artifact.source == artifact.source and artifact_is_covered_by(claimed_artifact, artifact):
                continue
            if claimed_target == target or claimed_target in target.parents or target in claimed_target.parents:
                return claimed_artifact
        return None

    @staticmethod
    def _manifest_destination(artifacts_dir: Path, target: Path) -> str:
        if target == artifacts_dir:
            return "artifacts"
        return f"artifacts/{target.relative_to(artifacts_dir).as_posix()}"

    def _write_manifest(self, artifacts_dir: Path, entries: list[ArtifactManifestEntry]) -> None:
        """Write the manifest, appending to the entries a previous pass wrote."""
        manifest_path = artifacts_dir / _MANIFEST_FILENAME
        existing: list[ArtifactManifestEntry] = []
        if manifest_path.exists():
            try:
                written = json.loads(manifest_path.read_text())
                existing = [ArtifactManifestEntry.model_validate(entry) for entry in written]
            except Exception:
                self.logger.debug("Failed to read existing artifacts manifest", exc_info=True)
        complete = [*existing, *entries]
        if not complete:
            return
        try:
            manifest_path.write_text(json.dumps([entry.model_dump(mode="json") for entry in complete], indent=2))
        except Exception as exc:
            if self.strict:
                raise Infra(
                    f"cannot collect artifact {_MANIFEST_FILENAME!r}: {type(exc).__name__}", retryable=True
                ) from exc
            self.logger.debug("Failed to write artifacts manifest", exc_info=True)


# --- verification --------------------------------------------------------------------------


class Verifier:
    """Harbor's `test.sh`: upload the tests, run them as `/tests`, read the reward they wrote."""

    def __init__(
        self,
        *,
        verifier: VerifierConfig,
        task_paths: TaskPaths,
        trial_paths: TrialPaths,
        trial: Trial,
        logger: logging.Logger,
        skip_tests_upload: bool,
    ) -> None:
        self.verifier = verifier
        self.task_paths = task_paths
        self.trial_paths = trial_paths
        self.trial = trial
        self.logger = logger
        self.skip_tests_upload = skip_tests_upload
        self.file_filter = TaskFileFilter(task_paths.task_dir)

    async def verify(self) -> dict[str, float | int]:
        test_source_dirs, tests_source_dir, host_test_path = self._resolve_tests()
        await self._remove_reward_files()
        if not self.skip_tests_upload:
            self.file_filter.require_included(host_test_path)
            for source_dir in test_source_dirs:
                selection = self.file_filter.select(source_dir)
                if not selection.relative_paths:
                    continue
                with selected_directory(selection) as staged:
                    await self.trial.upload_dir(staged, str(EnvironmentPaths.TESTS_DIR))
        env = None
        if self.verifier.env:
            for key in self.verifier.env:
                if "api_key" in key.lower():
                    self.logger.debug(
                        "The verifier.env contains an API key (often the case with LLM-based verifiers). You will "
                        "incur costs associated with the API calls."
                    )
            env = resolve_env_vars(self.verifier.env)
        test_script_path = str(EnvironmentPaths.TESTS_DIR / host_test_path.relative_to(tests_source_dir).as_posix())
        test_stdout_path = str(
            EnvironmentPaths.VERIFIER_DIR
            / self.trial_paths.test_stdout_path.relative_to(self.trial_paths.verifier_dir).as_posix()
        )
        command = f"({shlex.quote(test_script_path)}) > {shlex.quote(test_stdout_path)} 2>&1"
        await self.trial.exec(f"chmod +x {shlex.quote(test_script_path)}", user="root")
        await self.trial.exec(command, env=env)
        try:
            await self.trial.download_dir(str(EnvironmentPaths.VERIFIER_DIR), self.trial_paths.verifier_dir)
        except Exception as error:
            raise RuntimeError("Failed to download verifier directory from environment") from error
        if self.trial_paths.reward_json_path.exists():
            return self._parse_reward_json()
        if self.trial_paths.reward_text_path.exists():
            return self._parse_reward_text()
        raise RewardFileNotFoundError(
            f"No reward file found at {self.trial_paths.reward_text_path} or {self.trial_paths.reward_json_path}"
        )

    def _resolve_tests(self) -> tuple[list[Path], Path, Path]:
        if self.skip_tests_upload:
            return [], self.task_paths.tests_dir, self.task_paths.test_path_for(self.trial.os)
        discovered = self.task_paths.discovered_test_path_for(self.trial.os)
        if discovered is None:
            raise FileNotFoundError(
                f"No test script found in: {self.task_paths.tests_dir} (target OS: {self.trial.os.value})"
            )
        return [self.task_paths.tests_dir], self.task_paths.tests_dir, discovered

    async def _remove_reward_files(self) -> None:
        """Discard a stale reward without removing the verifier's other inputs or logs."""
        command = "rm -f -- " + " ".join(
            shlex.quote(str(path)) for path in (EnvironmentPaths.REWARD_TEXT_PATH, EnvironmentPaths.REWARD_JSON_PATH)
        )
        result = await self.trial.exec(command, user="root")
        if result.return_code != 0:
            raise RuntimeError(
                f"Failed to remove verifier reward files (exit code {result.return_code}): "
                f"{result.stderr or result.stdout}"
            )
        self.trial_paths.reward_text_path.unlink(missing_ok=True)
        self.trial_paths.reward_json_path.unlink(missing_ok=True)

    def _parse_reward_text(self) -> dict[str, float | int]:
        if self.trial_paths.reward_text_path.stat().st_size == 0:
            raise RewardFileEmptyError(f"Reward file is empty at {self.trial_paths.reward_text_path}")
        try:
            value = float(self.trial_paths.reward_text_path.read_text())
        except (ValueError, TypeError) as error:
            raise VerifierOutputParseError(
                f"Failed to parse rewards from text file {self.trial_paths.reward_text_path}"
            ) from error
        if not math.isfinite(value):
            raise VerifierOutputParseError(
                f"Non-finite reward {value!r} in text file {self.trial_paths.reward_text_path}"
            )
        return {"reward": value}

    def _parse_reward_json(self) -> dict[str, float | int]:
        if self.trial_paths.reward_json_path.stat().st_size == 0:
            raise RewardFileEmptyError(f"Reward file is empty at {self.trial_paths.reward_json_path}")
        try:
            rewards = json.loads(self.trial_paths.reward_json_path.read_text())
        except (ValueError, TypeError) as error:
            raise VerifierOutputParseError(
                f"Failed to parse rewards from JSON file {self.trial_paths.reward_json_path}"
            ) from error
        values = rewards.values() if isinstance(rewards, dict) else [rewards]
        for value in values:
            if not isinstance(value, (int, float)):
                raise VerifierOutputParseError(
                    f"Non-numeric reward {value!r} in JSON file {self.trial_paths.reward_json_path}"
                )
            if isinstance(value, float) and not math.isfinite(value):
                raise VerifierOutputParseError(
                    f"Non-finite reward {value!r} in JSON file {self.trial_paths.reward_json_path}"
                )
        if not isinstance(rewards, dict):
            return {"reward": rewards}
        # A JSON `true` is a number to Harbor's model, which widens it to an int.
        return {name: int(value) if isinstance(value, bool) else value for name, value in rewards.items()}


def resolve_env_vars(env: dict[str, str]) -> dict[str, str]:
    """`${VAR}` and `${VAR:-default}` from the host's environment; a literal value is passed through."""
    resolved: dict[str, str] = {}
    for key, value in env.items():
        match = _TEMPLATE_PATTERN.fullmatch(value)
        if match:
            name, default = match.group(1), match.group(2)
            if name in os.environ:
                resolved[key] = os.environ[name]
            elif default is not None:
                resolved[key] = default
            else:
                raise ValueError(f"Environment variable '{name}' not found in host environment")
        else:
            resolved[key] = value
    return resolved
