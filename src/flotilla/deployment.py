"""One consumer entry point for a platform.

Consumers load a platform once and ask it for everything platform-side: the platform
credential, clients, task planning, run limits and task validation. They never read the
configuration's internal tables (backend sections, storage settings).
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any

from flotilla._io import owned_io
from flotilla.compose.plan_task import DEFAULT_RESOURCES, EnvironmentResources
from flotilla.config import PlatformConfig
from flotilla.models.plan import TrialPlan
from flotilla.runtime.client import Flotilla, with_options
from flotilla.runtime.types import CleanupError, OpenOptions, RuntimeEvent

if TYPE_CHECKING:
    from flotilla.compose.plan_task import ImageConfigSource
    from flotilla.compose.task import HarborTask


@dataclass
class TaskValidation:
    """Validation outcome of one task; failures are reported, never raised."""

    task: str
    passed: bool = False
    environments: list[dict[str, Any]] = field(default_factory=list)
    roles: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


OptionsFactory = Callable[[str, TrialPlan], OpenOptions]


def _environments_of(task_dir: Path) -> list[HarborTask]:
    """The task's environments in `main`, `verifier` order, refusing more than the two roles."""
    from flotilla.compose.harbor_source import task_environments

    environments = task_environments(task_dir)
    if len(environments) > 2:
        raise ValueError("a task has at most two environments: the agent's and a separate verifier's")
    return environments


def _sizes(plan: TrialPlan) -> dict[str, dict[str, str]]:
    """A plan's services and the size each resolved to: what validation reports and what the platform is asked for."""
    return {name: {"cpu": unit.resources.cpu, "memory": unit.resources.memory} for name, unit in plan.units.items()}


class Deployment:
    def __init__(self, config: PlatformConfig) -> None:
        self._config = config
        self._image_configs: ImageConfigSource | None = None

    @classmethod
    def from_toml(cls, path: str | Path, *, credentials: str | Path | None = None) -> Deployment:
        """Load a platform from its TOML file; optionally bind its credential.

        A consumer holding the config already passes it to `Deployment(config)`. This is for a
        process that only has a file path, which is also what `flotilla gc` takes.
        """
        deployment = cls(PlatformConfig.from_toml(path))
        if credentials is not None:
            deployment.bind_credentials(credentials)
        return deployment

    @property
    def config(self) -> PlatformConfig:
        """An independent copy, for callers that need a setting not exposed here."""
        return self._config.model_copy(deep=True)

    def bind_credentials(self, path: str | Path) -> None:
        """Bind only this deployment's credential variable from a literal KEY=value file.

        Other lines are ignored, so one private file may also hold the consumer's own keys.
        An existing, different value in the process environment is a conflict, not overwritten.
        """
        name = self._config.backend_settings.credential_env
        values = read_env_file(path)
        value = values.get(name, "")
        if not value:
            raise ValueError(f"credential file {path} does not set {name} (platform credential)")
        existing = os.environ.get(name)
        if existing is not None and existing != value:
            raise ValueError(f"environment variable {name} conflicts with the credential file")
        os.environ[name] = value

    def client(self, *, on_event: Callable[[RuntimeEvent], None] | None = None) -> Flotilla:
        return Flotilla(config=self._config, on_event=on_event)

    @property
    def image_configs(self) -> ImageConfigSource:
        """Image configs by digest, for as long as this deployment object lives.

        A digest names one config forever, so the only cost of a second task naming the same
        image is a dict lookup. One cache shared by every plan this deployment resolves.
        """
        if self._image_configs is None:
            self._image_configs = self._config.image_configs()
        return self._image_configs

    def close(self) -> None:
        """Release the image-config reader this deployment asked its backend for. Safe to call again."""
        if self._image_configs is not None:
            self._image_configs.close()

    def plan_environment(
        self,
        task: HarborTask,
        task_dir: Path,
        options: OpenOptions | None = None,
        default_resources: EnvironmentResources = DEFAULT_RESOURCES,
    ) -> TrialPlan:
        """Resolve a task directory already read into the trial `open` would create, creating nothing.

        A graded task is read once and planned once per environment: `validate` and the harbor
        adapter land each environment here. Read the task through `plan` instead when there is
        only one environment to plan. `default_resources` sizes every service whose task declares
        none; it is the caller's, not the deployment's.
        """
        plan = self._config.plan_for(task, task_dir, self.image_configs, default_resources)
        return with_options(plan, options or OpenOptions())

    def plan(
        self,
        task_dir: Path,
        options: OpenOptions | None = None,
        *,
        default_resources: EnvironmentResources = DEFAULT_RESOURCES,
    ) -> TrialPlan:
        """Read one task directory and resolve it into the trial `open` would create.

        Local and synchronous, so a caller can plan and check a whole set of tasks before
        spending a sandbox on any of it, and so the cost of planning is visible rather than
        hidden inside an await. `options` is the same `OpenOptions` `open` takes; fold the run's
        own choices into the plan here, or hand them to `open` alongside it.
        """
        from flotilla.compose.task import load_task

        options = options or OpenOptions()
        task = load_task(task_dir, compose_environment=options.parameters)
        return self.plan_environment(task, task_dir, options, default_resources)

    def run_timeout(self) -> float:
        """Upper bound for one run inside an opened environment."""
        return self._config.runtime.run_timeout_s

    async def validate(
        self, paths: Iterable[Path], *, sandboxes: bool = False, options: OptionsFactory | None = None
    ) -> list[TaskValidation]:
        """Validate every task; optionally start each non-verifier environment once.

        Each failure is recorded on its task rather than raised, so one malformed task does not
        hide the rest of the set. `options` supplies per-role open options in sandbox mode.
        A separate verifier environment is opened only through grading after a run; a shared
        verifier is main itself, which must still start here.
        """
        fleet = self.client()
        results: list[TaskValidation] = []
        try:
            for task_dir in paths:
                result = TaskValidation(task=str(task_dir))
                results.append(result)
                try:
                    # The task read and the registry lookup are synchronous; a thread owns them so this loop stays free.
                    environments = await owned_io(_environments_of, task_dir)
                    roles = ["main"] if len(environments) == 1 else ["main", "verifier"]
                    for role, environment in zip(roles, environments, strict=True):
                        plan = await owned_io(self.plan_environment, environment, task_dir)
                        result.environments.append(_sizes(plan))
                        if not sandboxes or role == "verifier":
                            continue
                        handle = await fleet.open(plan, options(role, plan) if options else OpenOptions())
                        try:
                            context = plan.units[plan.agent].context
                            result.roles.append({"role": role, "uid": context.uid, "gid": context.gid})
                            await handle.check()
                        finally:
                            await handle.release()
                    result.passed = True
                except Exception as exc:
                    result.error = f"{type(exc).__name__}: {exc}"
        finally:
            report = await fleet.close()
            if not report.clean:
                raise CleanupError(report)
        return results

    async def __aenter__(self) -> Deployment:
        return self

    async def __aexit__(
        self, typ: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()


# Explicit credential-file loading for CPU tools; never execute shell code.


def load_env_file(path: str | Path) -> None:
    """Load literal KEY=value assignments. No expansion, sourcing or logging values."""
    os.environ.update(read_env_file(path))


def read_env_file(path: str | Path) -> dict[str, str]:
    """Parse literal KEY=value assignments without touching the process environment."""
    values: dict[str, str] = {}
    for number, line in enumerate(Path(path).read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, raw = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"invalid environment assignment at line {number}")
        try:
            parts = shlex.split(raw, comments=True)
        except ValueError:
            raise ValueError(f"invalid environment quoting at line {number}") from None
        if len(parts) > 1:
            raise ValueError(f"quote whitespace in environment value at line {number}")
        if key in values:
            raise ValueError(f"duplicate environment variable {key} at line {number}")
        values[key] = parts[0] if parts else ""
    return values
