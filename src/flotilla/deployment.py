"""One consumer entry point for a platform.

Consumers load a platform once and ask it for everything platform-side: the platform
credential, clients, task planning, setup budgets, capacity peaks, task validation and
read-only runtime layer mounts. They never read the configuration's internal tables
(backend sections, timeout names, storage settings).
"""

from __future__ import annotations

import os
import re
import shlex
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any

from flotilla._io import owned_io
from flotilla.config import PlatformConfig, platform_key
from flotilla.core.anchor import Anchor
from flotilla.models.plan import TrialPlan
from flotilla.models.platform import memory
from flotilla.platform.base import SharedVolume
from flotilla.runtime.client import Flotilla, reservation, with_options
from flotilla.runtime.types import CleanupError, OpenOptions, RuntimeEvent

if TYPE_CHECKING:
    from flotilla.compose.plan_task import ImageConfigSource
    from flotilla.compose.task import HarborTask

# Phases that bring one environment from creation to started services (seconds, summed worst case).
_SETUP_PHASES = ("create", "address", "wire", "hosts", "upload", "prepare", "start_max")


def memory_gib(value: str) -> float:
    """A Kubernetes-style memory quantity in GiB."""
    normalized = memory(value)
    suffix = normalized[-2:] if normalized.endswith("i") else ""
    number = normalized[:-2] if suffix else normalized
    multiplier = 1024 ** ("KMGT".index(suffix[0]) + 1) if suffix else 1
    return float(Decimal(number) * multiplier / 1024**3)


@dataclass(frozen=True)
class RuntimeLayers:
    """The deployment's [agent_runtime] layers resolved to storage keys on one storage root.

    `root_identity` is the backend identity of that root at resolution time, so a layer set
    recorded earlier (for example in a run snapshot) is rejected if the storage moved.
    """

    root: str
    root_identity: str
    keys: Mapping[str, str]


@dataclass(frozen=True)
class DatasetPeak:
    """Independent per-role maxima over a set of task directories; conservative for mixed tasks."""

    records: int
    services: int = 0
    cpu: float = 0.0
    memory_gib: float = 0.0
    reserved_instances: int = 0
    reserved_cpu: float = 0.0
    reserved_memory_gib: float = 0.0


@dataclass
class TaskValidation:
    """Validation outcome of one task; failures are reported, never raised."""

    task: str
    passed: bool = False
    environments: list[dict[str, Any]] = field(default_factory=list)
    roles: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


OptionsFactory = Callable[[str, TrialPlan], OpenOptions]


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

    @property
    def trial_concurrency(self) -> int:
        return self._config.limits.trial_concurrency

    @property
    def instance_budget(self) -> int:
        return self._config.limits.instance_budget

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

    def plan_environment(self, task: HarborTask, task_dir: Path, options: OpenOptions | None = None) -> TrialPlan:
        """Resolve a task directory already read into the trial `open` would create, creating nothing.

        A graded task is read once and planned once per environment: `validate` and the harbor
        adapter land each environment here. Read the task through `plan` instead when there is
        only one environment to plan.
        """
        plan = self._config.plan_for(task, task_dir, self.image_configs)
        return with_options(plan, options or OpenOptions())

    def plan(self, task_dir: Path, options: OpenOptions | None = None) -> TrialPlan:
        """Read one task directory and resolve it into the trial `open` would create.

        Local and synchronous, so a caller can plan and check a whole set of tasks before
        spending a sandbox on any of it, and so the cost of planning is visible rather than
        hidden inside an await. `options` is the same `OpenOptions` `open` takes; fold the run's
        own choices into the plan here, or hand them to `open` alongside it.
        """
        from flotilla.compose.task import load_task

        options = options or OpenOptions()
        parameters = {**self._config.runtime_params, **options.parameters}
        return self.plan_environment(load_task(task_dir, compose_environment=parameters), task_dir, options)

    @asynccontextmanager
    async def management_anchor(self) -> AsyncIterator[Anchor]:
        """A temporary Anchor for shared-storage work outside a run: publishing or checking a share release.

        It is the only way to reach shared storage, because nothing else may write there, and it is
        deliberately not a client: a bounded management anchor claims none of the capabilities a task
        needs. It creates no `launches/<id>` directory, so it never becomes a gc candidate.
        """
        from flotilla.platform.clock import SystemClock

        clock = SystemClock()
        platform = self._config.build_platform(clock=clock, caps=self._config.management_capabilities())
        anchor = Anchor(platform, clock, f"mgmt-{uuid.uuid4().hex[:12]}", self._config.anchor_settings())
        try:
            await anchor.start()
            yield anchor
        finally:
            await anchor.close()
            await platform.aclose()

    def run_timeout(self) -> float:
        """Upper bound for one run inside an opened environment."""
        return self._config.runtime.run_timeout_s

    def setup_budget(self) -> float:
        """Worst-case seconds from creating one environment to its started services.

        The per-phase timeouts are each the documented worst case, but a single open is also
        bounded end to end by ``runtime.startup_timeout_s``; the smaller of the two is the
        real upper bound.
        """
        timeouts = self._config.timeouts
        total = float(sum(getattr(timeouts, name) for name in _SETUP_PHASES))
        return min(total, float(self._config.runtime.startup_timeout_s))

    def _environments_of(self, task_dir: Path) -> list[HarborTask]:
        """The task's environments in `main`, `verifier` order, refusing more than the two roles.

        Reading the directory is local, so callers use this to size or validate a whole set of
        tasks before spending a sandbox on any of it.
        """
        from flotilla.compose.harbor_source import task_environments

        environments = task_environments(task_dir, compose_environment=self._config.runtime_params)
        if len(environments) > 2:
            raise ValueError("a task has at most two environments: the agent's and a separate verifier's")
        return environments

    def dataset_peak(self, paths: Iterable[Path]) -> DatasetPeak:
        """Largest single-environment demand across task directories; a local calculation needing only the registry."""
        peak: dict[str, float] = {}
        records = 0
        for task_dir in paths:
            records += 1
            for environment in self._environments_of(task_dir):
                plan = self.plan_environment(environment, task_dir)
                budget = reservation(plan)
                resources = budget.resources.values()
                cpu = sum(float(r["cpu"]) for r in resources)
                gib = sum(memory_gib(r["memory"]) for r in resources)
                shape = {
                    "services": len(budget.resources),
                    "cpu": cpu,
                    "memory_gib": gib,
                    "reserved_instances": budget.instances,
                    "reserved_cpu": cpu * budget.copies,
                    "reserved_memory_gib": gib * budget.copies,
                }
                for key, value in shape.items():
                    peak[key] = max(peak.get(key, 0), value)
        if not records:
            raise ValueError("empty dataset")
        return DatasetPeak(
            records=records,
            services=int(peak["services"]),
            cpu=peak["cpu"],
            memory_gib=peak["memory_gib"],
            reserved_instances=int(peak["reserved_instances"]),
            reserved_cpu=peak["reserved_cpu"],
            reserved_memory_gib=peak["reserved_memory_gib"],
        )

    def storage_identity(self, root: str = "work") -> str:
        """Backend identity of the work root or a named read-only input root."""
        return self._config.storage_settings_for(root).root

    def runtime_layers(self) -> RuntimeLayers:
        """The [agent_runtime] layers as storage keys; layer names are not interpreted."""
        runtime = self._config.agent_runtime
        if runtime is None:
            raise ValueError("the deployment declares no [agent_runtime] runtime layers")
        # The runtime is a read-only input: it may live on a separately shared input root.
        root = runtime.input or "work"
        storage = self._config.storage_settings_for(root)
        keys = {name: platform_key(layer.platform_root, storage) for name, layer in runtime.layers.items()}
        return RuntimeLayers(root=root, root_identity=storage.root, keys=keys)

    def runtime_options(
        self,
        plan: TrialPlan,
        layers: RuntimeLayers,
        mount_paths: Mapping[str, str],
        **options: Any,
    ) -> OpenOptions:
        """Open options mounting each layer read-only into the manifest's agent service, in `mount_paths` order."""
        if layers.root_identity != self.storage_identity(layers.root):
            raise ValueError("runtime layer storage root does not match the deployment")
        if set(mount_paths) != set(layers.keys):
            raise ValueError(f"mount paths must name exactly the runtime layers {sorted(layers.keys)}")
        volumes = tuple(
            SharedVolume(key=layers.keys[name], mount_path=mount_paths[name], read_only=True, root=layers.root)
            for name in mount_paths
        )
        return OpenOptions(external_mounts={plan.agent: volumes}, **options)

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
                    environments = await owned_io(self._environments_of, task_dir)
                    roles = ["main"] if len(environments) == 1 else ["main", "verifier"]
                    for role, environment in zip(roles, environments, strict=True):
                        plan = await owned_io(self.plan_environment, environment, task_dir)
                        result.environments.append(asdict(fleet.reservation(plan)))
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
