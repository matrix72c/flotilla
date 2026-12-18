"""Deployment configuration: the platform, its backend, its storage and the platform facts a request is built around.

The `[section]` tables live in `flotilla.config.sections`; the built-in backend's settings and
class live with the backend in `flotilla.platform.opensandbox`. This module holds the platform
schema that ties them together, the backend registry, and the `flotilla.config` import surface.
"""

from __future__ import annotations

import os
import re
import shlex
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import Field, ValidationError, model_validator

from flotilla.backends import BUILTIN, Backend, BackendSettings, Pacing
from flotilla.config.sections import (
    ConfigError,
    PlatformFacts,
    Process,
    Reaper,
    Registry,
    Runtime,
    Storage,
    StorageSandbox,
    Transfer,
    _Model,
)
from flotilla.core.labels import ROLE, ROLE_STORAGE
from flotilla.core.runtime import MonitorSettings
from flotilla.core.trial import TrialSettings
from flotilla.platform.base import (
    DEVICES,
    SECURITY_OPTIONS,
    WORK_ROOT,
    Capabilities,
    Clock,
    Platform,
    check_root_name,
)
from flotilla.platform.docker.backend import DockerBackend
from flotilla.platform.opensandbox import ExecdSettings, NetworkSettings, StorageSettings
from flotilla.platform.opensandbox.backend import OpenSandboxBackend
from flotilla.platform.opensandbox.filesystem import FilesystemSettings
from flotilla.platform.opensandbox.settings import OpenSandbox, OpenSandboxNetwork
from flotilla.storage.sandbox import SandboxSettings, SandboxStorage

if TYPE_CHECKING:
    from flotilla.compose.plan_task import ImageConfigSource


class PlatformConfig(_Model):
    """One platform's configuration: the schema `from_toml` and `from_mapping` validate.

    A site writes it as a TOML file, because the file is the form a spec takes across
    processes -- `flotilla gc`, a Harbor worker, an operator's shell. A program holding
    the values constructs the model directly; nothing distinguishes the two afterwards.
    """

    backend: str = BUILTIN
    opensandbox: OpenSandbox | None = None  # built-in backend table
    # Third-party backend tables, validated by the selected backend's settings model.
    backends: dict[str, dict[str, Any]] = Field(default_factory=dict)
    storage: Storage
    # Named read-only roots for external read-only payloads (e.g. an owner's storage shared
    # read-only with this deployment, or a consumer's runtime layers). Launch and trial state always
    # stay on `storage`.
    inputs: dict[str, Storage] = Field(default_factory=dict)
    platform: PlatformFacts = PlatformFacts()
    registry: Registry = Registry()
    runtime: Runtime = Runtime()
    process: Process = Process()
    transfer: Transfer = Transfer()
    reaper: Reaper = Reaper()

    @model_validator(mode="after")
    def _timing_against_platform(self) -> PlatformConfig:
        """Gc and storage sandbox timing has to fit the platform's own numbers, which `[platform]` states."""
        problems = []
        visibility = self.platform.list_visibility_s
        if not visibility < self.reaper.gc_window:
            problems.append(
                f"requires platform.list_visibility_s < reaper.gc_window ({visibility} >= {self.reaper.gc_window})"
            )
        max_ttl = self.platform.max_ttl_s
        sandbox = self.storage.sandbox
        if max_ttl is not None and sandbox is not None and sandbox.ttl_s > max_ttl:
            problems.append(f"storage.sandbox.ttl_s {sandbox.ttl_s} exceeds platform.max_ttl_s {max_ttl}")
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @model_validator(mode="before")
    @classmethod
    def _removed(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        moved = {
            "preparation": "removed: open no longer builds images; a task's [environment].build_timeout_sec is the "
            "budget for opening its group",
            "storage_sandbox": "moved to [storage.sandbox]: it is the work storage's driver config",
            "datasets": "removed: task files are read from the task directory the run names and uploaded into each "
            "sandbox, so nothing is published or mounted per dataset; pass the task directory (or dataset root) to "
            "the run or flotilla validate instead",
            "network": "removed: a phase reaches what the task's network_mode and allowed_hosts say; the hosts a "
            "run needs are RunConfig.added_hosts, and the mode of a task that names none is "
            "RunConfig.default_network_mode",
            "resources": "removed: a service's default size is a run setting (RunConfig.default_resources); "
            "a service's own size is [environment.services.<name>] (cpus, memory_mb), in the task or the run config",
            "limits": "removed: the caller controls concurrency, and the backend paces its own API calls in its own "
            "table: opensandbox create, reap and exec",
            "timeouts": "removed: one budget bounds the whole open (the task's [environment].build_timeout_sec); "
            "teardown is runtime.close_timeout_s",
            "agent_overlay": "removed: nothing adds an agent's environment from the deployment; write it in the task "
            "or in the run config",
            "runtime_params": "removed: interpolation values are per run (RunConfig.params)",
        }
        if removed := sorted(set(data) & set(moved)):
            raise ValueError(f"[{removed[0]}] {moved[removed[0]]}")
        return data

    @model_validator(mode="after")
    def _local(self) -> PlatformConfig:
        for name in self.inputs:
            check_root_name(name)
            if name == WORK_ROOT:
                raise ValueError(f"[inputs.{WORK_ROOT}] is reserved for [storage]")
            if self.inputs[name].sandbox is not None:
                raise ValueError(f"[inputs.{name}.sandbox]: an input is only mounted, so it has no storage sandbox")
        backend = backend_of(self.backend)
        if self.backend == BUILTIN:
            if self.backends:
                raise ValueError("[backends.*] tables are only read for third-party backends; use [opensandbox]")
            if self.opensandbox is None:
                raise ValueError("[opensandbox] is required (or select another backend with backend = ...)")
        else:
            if self.opensandbox is not None:
                raise ValueError(f"[opensandbox] is set but backend = {self.backend!r}")
            if self.backend not in self.backends:
                raise ValueError(f"backend = {self.backend!r} requires a [backends.{self.backend}] table")
            if unused := sorted(set(self.backends) - {self.backend}):
                raise ValueError(f"[backends.*] tables for unselected backends: {', '.join(unused)}")
        problems = backend.check(self.backend_settings, self)
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @classmethod
    def from_toml(cls, path: str | Path) -> PlatformConfig:
        """Load a platform's TOML file, the form a spec takes across processes.

        `flotilla gc` exists precisely because a crashed launch leaves nobody to call the SDK,
        and a Harbor worker starts with no spec but a path: both load the same file the client
        loaded. Reading the file is as trusted as the recipe that holds it.
        """
        try:
            with open(path, "rb") as handle:
                data = tomllib.load(handle)
        except OSError as exc:
            raise ConfigError([f"cannot read {path}: {exc}"]) from exc
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError([f"{path} is not valid TOML: {exc}"]) from exc
        return cls.model_validate(data)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> PlatformConfig:
        """Validate a mapping as a spec, the inverse of `model_dump(mode="json")`.

        For a caller holding a spec as plain data: a recipe reading its own file, or a process
        receiving one over a wire. A spec names no relative path, so nothing has to be resolved
        on the way in or out.
        """
        return cls.model_validate(data)

    @property
    def backend_settings(self) -> BackendSettings:
        """The selected backend's validated table: `[opensandbox]` or `[backends.<name>]`."""
        if self.backend == BUILTIN:
            return self.opensandbox_settings()
        table = self.backends[self.backend]
        try:
            return backend_of(self.backend).settings_model.model_validate(table)
        except ValidationError as exc:
            # Re-raise with the TOML path; `hide_input_in_errors` keeps values out of the message.
            prefix = f"backends.{self.backend}"
            raise ValueError(
                "; ".join(f"{'.'.join([prefix, *map(str, e['loc'])])}: {e['msg']}" for e in exc.errors())
            ) from None

    def opensandbox_settings(self) -> OpenSandbox:
        if self.opensandbox is None:
            raise ConfigError([f"backend {self.backend!r} has no [opensandbox] settings"])
        return self.opensandbox

    @property
    def egress_allowlist(self) -> tuple[str, ...] | None:
        return self.opensandbox.network.egress_allowlist if self.opensandbox is not None else None

    def image_configs(self) -> ImageConfigSource:
        """Where compose reads each image's config from, as the selected backend provides it.

        Flotilla builds no image, so an image's `Entrypoint`, `Cmd`, `WorkingDir` and `User` have
        to come from somewhere a sandbox creation can use: the built-in backend reads them from
        the registry; a backend with its own image store reads them its own way.
        """
        return backend_of(self.backend).image_configs(self.backend_settings, self)

    def platform_capabilities(self) -> Capabilities:
        """What this deployment may be asked for.

        Everything a platform either does or refuses is assumed available, because asking and
        being refused is a better error than a report that was accurate last month. The values
        that cannot work that way are the `[platform]` facts: numbers a request has to be built
        around, where a wrong value misbehaves later instead of refusing now.
        """
        facts = self.platform
        caps = Capabilities(
            max_label_value_len=facts.max_label_value_len,
            list_visibility_s=facts.list_visibility_s,
            max_ttl_seconds=facts.max_ttl_s,
            link=True,
            link_udp=True,
            link_max_members=facts.link_max_members,
            external_forms=frozenset({"none", "any", "allowlist"}),  # the backend narrows this
            shared_volume=True,
            privileged=True,
            devices=frozenset(DEVICES),
            readonly_rootfs=True,
            native_tmpfs=True,
            shm_size=True,
            security=SECURITY_OPTIONS,
        )
        return backend_of(self.backend).capabilities(self.backend_settings, self, caps)

    def filesystem_settings(self) -> FilesystemSettings:
        return FilesystemSettings(self.opensandbox_settings().filesystem_protocol)

    def bind_credentials(self, path: str | Path) -> None:
        """Bind only this platform's credential variable from a literal KEY=value file (`read_env_file`).

        Other lines are ignored, so one private file may also hold the caller's own keys, such as the variables
        `registry.credential_envs` names. An existing, different value in the process environment is a
        conflict, not overwritten.
        """
        name = self.backend_settings.credential_env
        if name is None:
            return  # the backend needs no credential
        value = read_env_file(path).get(name, "")
        if not value:
            raise ValueError(f"credential file {path} does not set {name} (platform credential)")
        existing = os.environ.get(name)
        if existing is not None and existing != value:
            raise ValueError(f"environment variable {name} conflicts with the credential file")
        os.environ[name] = value

    def credential(self, environ: Mapping[str, str] | None = None) -> str:
        """Read the platform credential from the environment; the error names only the variable. A backend that
        needs no credential gets the empty string."""
        env = os.environ if environ is None else environ
        name = self.backend_settings.credential_env
        if name is None:
            return ""
        value = env.get(name, "")
        if not value:
            raise ConfigError([f"environment variable {name} is not set (platform credential)"])
        return value

    def build_platform(self, *, clock: Clock, caps: Capabilities) -> Platform:
        """Construct the selected backend's platform client; the caller owns it and calls `aclose()`."""
        return backend_of(self.backend).build(
            self.backend_settings, self, clock=clock, credential=self.credential(), caps=caps, pacing=self.pacing()
        )

    def pacing(self) -> Pacing:
        """The pace the selected backend gives its own API calls."""
        return backend_of(self.backend).pacing(self.backend_settings)

    def work_storage(self, platform: Platform, clock: Clock, *, labels: Mapping[str, str]) -> SandboxStorage:
        """The work storage, its file operations run in storage sandboxes carrying `labels` (with the storage role).
        Without `[storage.sandbox]` it still mounts; a file operation on it fails."""
        sandbox = self.storage.sandbox
        settings = None if sandbox is None else SandboxSettings(image=sandbox.image, ttl_s=sandbox.ttl_s)
        return SandboxStorage(WORK_ROOT, platform, clock, settings, labels={**labels, ROLE: ROLE_STORAGE})

    def trial_settings(self) -> TrialSettings:
        """The platform-side settings a trial runs with; the open budget and each phase's egress come from the task."""
        return TrialSettings(ttl_s=self.reaper.trial_ttl, process_poll_s=self.process.poll_interval)

    def monitor_settings(self) -> MonitorSettings:
        # Renewal timing is clamped to the TTL cap once, in the Monitor.
        return MonitorSettings(
            check_timeout_s=self.runtime.check_timeout_s,
            ttl_s=self.reaper.trial_ttl,
            renew_before_s=self.reaper.renew_before_s,
            renew_margin_s=self.reaper.renew_margin_s,
        )

    def network_settings(self) -> NetworkSettings:
        n = self.opensandbox_settings().network
        return NetworkSettings(
            sandbox_cidrs=n.sandbox_cidrs,
            platform_cidrs=n.platform_cidrs,
            max_rules=n.max_rules,
            link=n.link,
            ingress=n.ingress,
        )

    def storage_settings(self) -> StorageSettings:
        return self.storage.settings()

    def input_settings(self) -> dict[str, StorageSettings]:
        return {name: root.settings() for name, root in self.inputs.items()}

    def storage_settings_for(self, root: str | None) -> StorageSettings:
        """Settings of the work root (`None`/`"work"`) or of a named read-only input root."""
        if root is None or root == WORK_ROOT:
            return self.storage.settings()
        if root not in self.inputs:
            raise ConfigError([f"no [inputs.{root}] storage root is configured"])
        return self.inputs[root].settings()

    def execd_settings(self) -> ExecdSettings:
        return ExecdSettings(
            output_limit_bytes=self.runtime.exec_output_limit_bytes,
            confirm_timeout_s=self.runtime.cancel_confirm_timeout_s,
        )


def read_env_file(path: str | Path) -> dict[str, str]:
    """Parse literal KEY=value assignments without touching the process environment.

    No expansion and no sourcing: a value is what the line says, shell quoting removed. Errors name the line,
    never a value.
    """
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


_BACKEND_NAME = re.compile(r"[a-z][a-z0-9_-]*")

#: The in-tree backend table: registering a backend means adding it here.
BACKENDS: dict[str, Backend[Any]] = {BUILTIN: OpenSandboxBackend(), "docker": DockerBackend()}


def backend_of(name: str) -> Backend[Any]:
    """Look a backend up in `BACKENDS`, the whole discovery mechanism."""
    if not _BACKEND_NAME.fullmatch(name):
        raise ValueError(f"backend must match [a-z][a-z0-9_-]*: {name!r}")
    if (found := BACKENDS.get(name)) is None:
        raise ValueError(f"unknown backend {name!r}; in-tree: {', '.join(sorted(BACKENDS))}")
    return found


__all__ = [
    "BACKENDS",
    "ConfigError",
    "OpenSandbox",
    "OpenSandboxBackend",
    "OpenSandboxNetwork",
    "PlatformConfig",
    "PlatformFacts",
    "Process",
    "Reaper",
    "Registry",
    "Runtime",
    "Storage",
    "StorageSandbox",
    "Transfer",
    "backend_of",
    "read_env_file",
]
