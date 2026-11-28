"""Deployment configuration, explicit policy validation, and runtime settings."""

from __future__ import annotations

import ipaddress
import logging
import os
import posixpath
import re
import tomllib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from flotilla.backends import BUILTIN, Backend, BackendSettings
from flotilla.capabilities import ExternalTarget, IsolationEvidence, ProbeSettings
from flotilla.core.anchor import EXPIRY_MARGIN_S, AnchorSettings
from flotilla.core.reaper import ReaperSettings
from flotilla.core.runtime import MonitorSettings
from flotilla.core.trial import TrialSettings
from flotilla.models.paths import RESERVED, relative_path
from flotilla.platform.base import (
    DEVICES,
    RESERVED_MOUNTS,
    WORK_ROOT,
    Capabilities,
    Clock,
    ExternalPolicy,
    InstanceProfile,
    Platform,
    Resources,
    SharedVolume,
    check_root_name,
    overlaps,
)
from flotilla.platform.network import cluster_dns_address
from flotilla.platform.opensandbox import ExecdSettings, NetworkSettings, StorageSettings
from flotilla.platform.opensandbox import build as build_opensandbox
from flotilla.platform.opensandbox.filesystem import FilesystemProtocol, FilesystemSettings
from flotilla.platform.opensandbox.storage import check_claim_name, check_host_path, check_root_subpath
from flotilla.registry import ImageConfigs
from flotilla.resources import cpu, memory
from flotilla.share.release import BUILTIN_RELEASE, BUILTIN_RELEASE_SHA256

if TYPE_CHECKING:
    # Modules, not packages: importing this file must not pull the Compose parser in at runtime.
    from flotilla.compose.plan_task import ImageConfigSource
    from flotilla.compose.task import HarborTask
    from flotilla.models.plan import TrialPlan

#: Anchor renewal retry interval (`AnchorSettings.retry_interval_s`); the renew interval cannot be shorter.
ANCHOR_RETRY_S = AnchorSettings(image="x").retry_interval_s
PositiveFloat = Annotated[float, Field(gt=0)]
PositiveInt = Annotated[int, Field(gt=0)]
_RELEASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class ConfigError(ValueError):
    """Config does not match the deployment; provider `start` refuses. Lists every problem, not just the first."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("configuration validation failed:\n- " + "\n- ".join(problems))
        self.problems = problems


class _Model(BaseModel):
    # hide_input_in_errors: validation errors do not echo input, so a misplaced credential (e.g. unknown field
    # credential = "ak:sk") never reaches terminals or logs. Errors still carry the field path and reason.
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, allow_inf_nan=False)


class OpenSandboxNetwork(_Model):
    link: Literal["cidr", "sandbox"] = "cidr"
    ingress: Literal["deployment", "sandbox"] = "deployment"
    sandbox_cidrs: tuple[str, ...] = ()
    platform_cidrs: tuple[str, ...] = ()
    max_rules: PositiveInt = 4096

    @field_validator("sandbox_cidrs", "platform_cidrs")
    @classmethod
    def _cidrs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for cidr in value:
            ipaddress.ip_network(cidr, strict=False)
        return value


class OpenSandboxExecd(_Model):
    protocol: Literal["current", "legacy"] = "current"


class OpenSandbox(BackendSettings):
    """`[opensandbox]`: the built-in backend's table."""

    extensions: dict[str, Any] = Field(default_factory=dict)
    privileged_extensions: dict[str, Any] = Field(default_factory=dict)
    management_extensions: dict[str, Any] = Field(default_factory=dict)
    network: OpenSandboxNetwork = OpenSandboxNetwork()
    execd: OpenSandboxExecd = OpenSandboxExecd()
    filesystem_protocol: FilesystemProtocol = "upstream"
    create_fields: dict[str, Any] = Field(default_factory=dict)
    group_extension: str | None = (
        None  # `extensions` key for the placement group; unset if the deployment lacks group scheduling
    )
    # Connections per HTTP pool (control plane, internal commands, user commands). Requests beyond it wait in
    # flotilla before their deadlines start.
    max_connections: PositiveInt = 100


class Storage(_Model):
    volumes: Literal["host", "pvc"] = "host"
    host_path: str = ""
    claim_name: str = ""
    root_subpath: str = ""

    @model_validator(mode="after")
    def _storage(self) -> Storage:
        if self.volumes == "host":
            if self.claim_name:
                raise ValueError("storage.volumes = host does not use claim_name")
            check_host_path(self.host_path)
        elif self.volumes == "pvc":
            if self.host_path:
                raise ValueError("storage.volumes = pvc does not use host_path")
            check_claim_name(self.claim_name)
        else:
            raise ValueError(f"storage.volumes must be host or pvc: {self.volumes!r}")
        check_root_subpath(self.root_subpath)
        return self

    def settings(self) -> StorageSettings:
        return StorageSettings(
            volumes=self.volumes, host_path=self.host_path, claim_name=self.claim_name, root_subpath=self.root_subpath
        )


class Registry(_Model):
    """Read-only registry access, for the image configs the platform does not read itself.

    Credentials are not here: a deployment file goes into version control with a recipe, and a
    registry password must not travel with it. Each host names an environment variable holding
    `username:password`, read when a client is constructed.
    """

    #: Registry host -> name of the environment variable holding `username:password` for it.
    credential_envs: dict[str, str] = Field(default_factory=dict)
    #: Where to keep image configs between runs. A digest names one config forever, so entries
    #: never expire; without a path they live in memory for the life of the client only.
    config_cache: Path | None = None

    def credentials(self) -> dict[str, tuple[str, str]]:
        """Each host's credential, read from its environment variable; an unset one is skipped."""
        out: dict[str, tuple[str, str]] = {}
        for host, variable in self.credential_envs.items():
            value = os.environ.get(variable)
            if not value:
                continue
            user, separator, password = value.partition(":")
            if not separator or not user:
                raise ConfigError([f"{variable} must hold `username:password` for registry {host}"])
            out[host] = (user, password)
        return out


class Share(_Model):
    """Shared tools mounted at /.flotilla. Omit `[share]` to use the built-in BusyBox release."""

    release: str = BUILTIN_RELEASE
    release_sha256: str = BUILTIN_RELEASE_SHA256

    @property
    def builtin(self) -> bool:
        """Whether this is the built-in release, which runtime and probe start publish when missing."""
        return (self.release, self.release_sha256) == (BUILTIN_RELEASE, BUILTIN_RELEASE_SHA256)

    @field_validator("release")
    @classmethod
    def _release(cls, value: str) -> str:
        if not _RELEASE.fullmatch(value):
            raise ValueError(f"share.release must be a single path segment (alphanumerics and ._-): {value!r}")
        return value

    @field_validator("release_sha256")
    @classmethod
    def _sha(cls, value: str) -> str:
        if not _SHA256.fullmatch(value):
            raise ValueError("share.release_sha256 must be 64 lowercase hex characters")
        return value


class Network(_Model):
    """`external`: `"any"` or a narrow list (IP / CIDR / domain), compiled to `allowlist`; an empty list is `none`."""

    external: Literal["any"] | tuple[str, ...] = ()

    @field_validator("external")
    @classmethod
    def _narrow(cls, value: str | tuple[str, ...]) -> str | tuple[str, ...]:
        if isinstance(value, str):
            return value
        for target in value:
            if target.lower() == "any":
                raise ValueError('unrestricted egress is written external = "any" (a string), not a list item')
            net = _as_network(target)
            if net is not None and net.prefixlen == 0:
                raise ValueError(f'narrow list contains unrestricted target {target}: use external = "any" instead')
            if net is None and not _is_hostname(target):
                raise ValueError(f"external targets must be IP / CIDR or domain names: {target!r}")
        return value

    def policy(self) -> ExternalPolicy:
        if self.external == "any":
            return ExternalPolicy(mode="any")
        if not self.external:
            return ExternalPolicy(mode="none")
        cidrs = tuple(t for t in self.external if _as_network(t) is not None)
        hosts = tuple(t for t in self.external if _as_network(t) is None)
        return ExternalPolicy(mode="allowlist", hosts=hosts, cidrs=cidrs)


class Security(_Model):
    accept_insecure: frozenset[Literal["inbound_isolation", "exec_auth", "no_auto_mount"]] = frozenset()


class AgentOverlay(_Model):
    env: dict[str, str] = {}
    services: tuple[str, ...] | None = None


class Limits(_Model):
    create_rate: PositiveFloat = 5.0
    create_concurrency: PositiveInt = 64
    trial_concurrency: PositiveInt = 512
    instance_budget: PositiveInt = 4096
    reap_concurrency: PositiveInt = 16
    exec_rate: PositiveFloat = 500.0
    exec_timeout: PositiveFloat = 21600.0
    exec_concurrency: PositiveInt = 64
    anchor_concurrency: PositiveInt = 16
    admission_timeout: PositiveFloat = 3600.0  # default wait for a trial_concurrency/instance_budget slot


class Runtime(_Model):
    startup_timeout_s: PositiveFloat = 1800.0  # default open budget, from admission to ready
    check_timeout_s: PositiveFloat = 60.0
    run_timeout_s: PositiveFloat = 21600.0
    exec_default_timeout_s: PositiveFloat = 300.0
    cancel_confirm_timeout_s: PositiveFloat = 15.0
    exec_output_limit_bytes: PositiveInt = 8 * 1024 * 1024


class Timeouts(_Model):
    create: PositiveFloat = 600.0
    # One create request. A response lost in transit is recovered by listing labels, which only starts after this.
    create_request: PositiveFloat = 60.0
    # One sandbox staying pending; it is deleted and created again once. Some platforms never start a few
    # sandboxes of a burst, and waiting would hold their quota for the whole `create` budget. The default is
    # off when it is not below `create`.
    pending: PositiveFloat | None = 300.0
    address: PositiveFloat = 30.0
    wire: PositiveFloat = 60.0
    hosts: PositiveFloat = 30.0
    upload: PositiveFloat = 300.0
    prepare: PositiveFloat = 600.0
    start_max: PositiveFloat = 1800.0
    close: PositiveFloat = 60.0
    client_start: PositiveFloat = 300.0  # starting the client's anchor and checking the share, once per client

    @model_validator(mode="after")
    def _create_request(self) -> Timeouts:
        if self.create_request >= self.create:
            raise ValueError(
                "timeouts.create_request must be below timeouts.create, or lost responses are never recovered"
            )
        if self.pending is not None and self.pending >= self.create:
            if "pending" in self.model_fields_set:
                raise ValueError("timeouts.pending must be below timeouts.create, or a stuck sandbox is never replaced")
            # Preserve the effective disabled value in full snapshots. Otherwise revalidation
            # mistakes the omitted default for an explicitly configured, invalid deadline.
            object.__setattr__(self, "pending", None)
        return self


class Process(_Model):
    poll_interval: PositiveFloat = 2.0


class Transfer(_Model):
    """Client-side transfer settings: where a sandbox keeps its transfer scratch.

    A read-only-root sandbox ignores `scratch_dir` and keeps its scratch on the runtime mount,
    the one writable directory it has.
    """

    scratch_dir: str = "/tmp"

    @field_validator("scratch_dir")
    @classmethod
    def _scratch_dir(cls, value: str) -> str:
        if not value.startswith("/") or value.startswith("//") or posixpath.normpath(value) != value:
            raise ValueError("transfer.scratch_dir must be a canonical absolute path")
        if any(overlaps(value, reserved) for reserved in RESERVED_MOUNTS):
            raise ValueError(f"transfer.scratch_dir must not overlap {RESERVED_MOUNTS}")
        return value


class Reaper(_Model):
    anchor_image: str = ""  # anchor image (repo@sha256:..., ships /.flotilla/bin/busybox); required by provider
    anchor_ttl: PositiveInt = 600
    renew_interval: PositiveFloat = 30.0
    grace: PositiveFloat = 90.0  # G
    gc_window: PositiveFloat = 180.0  # W
    renew_before_s: PositiveFloat = 600
    renew_margin_s: PositiveFloat = 120
    trial_ttl: PositiveInt = 1800  # platform TTL per instance; long trials renew

    @model_validator(mode="after")
    def _timing(self) -> Reaper:
        # Renew interval well below G (two renewals). G + list_visibility_s < W needs [platform]: see below.
        ok = (
            self.renew_interval >= ANCHOR_RETRY_S
            and self.renew_interval * 2 <= self.grace < self.anchor_ttl - EXPIRY_MARGIN_S
        )
        if not ok:
            raise ValueError(
                f"requires renew_interval >= {ANCHOR_RETRY_S} and "
                f"renew_interval * 2 <= grace < anchor_ttl - {EXPIRY_MARGIN_S:g}"
            )
        if self.gc_window <= self.grace:
            raise ValueError("gc_window (W) must be greater than grace (G)")
        return self


class Resource(_Model):
    cpu: str
    memory: str

    @field_validator("cpu")
    @classmethod
    def _cpu(cls, value: str) -> str:
        return cpu(value)

    @field_validator("memory")
    @classmethod
    def _memory(cls, value: str) -> str:
        return memory(value)


class TaskResources(_Model):
    services: dict[str, Resource] = {}


class ResourceDefaults(_Model):
    default: Resource = Resource(cpu="1", memory="2Gi")
    services: dict[str, Resource] = {}
    tasks: dict[str, TaskResources] = {}

    def effective(self, task: str, service: str, declared: Mapping[str, str]) -> dict[str, str]:
        values = {**self.default.model_dump(), **declared}
        if service in self.services:
            values.update(self.services[service].model_dump())
        if task in self.tasks and service in self.tasks[task].services:
            values.update(self.tasks[task].services[service].model_dump())
        return values

    def for_services(self, task: str, declared: Mapping[str, Mapping[str, str]]) -> dict[str, Resources]:
        """The effective resource allocation used by preflight and creation.

        Takes the declarations rather than a `Project` so that configuration stays free of the
        Compose model: the runtime imports this module and must not pull the parser in with it.
        """
        return {name: Resources(**self.effective(task, name, dict(values))) for name, values in declared.items()}


class Prepare(_Model):
    """The attempt's own management sandbox: where attempt-owned storage is compiled."""

    management_profile: InstanceProfile = "default"
    management_resources: Resource | None = None  # None preserves the lightweight anchor default.
    management_network: Network = Field(default_factory=Network)
    management_mounts: tuple[SharedVolume, ...] = ()
    # Nonsecret connection settings only; credentials belong in explicit RO mounts.
    management_env: dict[str, str] = Field(default_factory=dict)
    concurrency: PositiveInt = 4
    workspace_timeout: PositiveFloat = 1800.0


class ProbeTarget(_Model):
    host: str
    port: Annotated[int, Field(ge=1, le=65535)]
    protocol: Literal["tcp", "udp"] = "tcp"

    service: Literal["echo", "https", "ntp"] = "echo"

    @model_validator(mode="after")
    def _service(self) -> ProbeTarget:
        ExternalTarget(self.host, self.port, self.protocol, self.service)
        return self

    @field_validator("host")
    @classmethod
    def _host(cls, value: str) -> str:
        try:
            ipaddress.ip_address(value)
        except ValueError:
            if not _is_hostname(value) or value.startswith("*."):
                raise ValueError("probe target host must be an IP address or exact hostname") from None
        return value


class PlatformFacts(_Model):
    """Platform properties a request cannot discover, so the deployment states them.

    Everything a platform either does or refuses is assumed available instead: asking for a device
    it has no runtime for, or a tmpfs it cannot mount, fails at create, and a clear refusal beats a
    report that was right last month. What cannot work that way is a number a request has to be
    built around -- how long a listing lags, how large a TTL may be -- because getting one wrong
    does not refuse anything, it just misbehaves later.
    """

    #: How long after a create request a listing can still first reveal the instance. GC waits
    #: this out before collecting, so a value below the truth can collect a live launch.
    list_visibility_s: PositiveFloat = 30.0
    #: The largest TTL the platform grants an instance, if it caps them. A trial's TTL is clamped
    #: to it, so a value above the truth lets a sandbox expire while its trial is still running.
    max_ttl_s: PositiveInt | None = None
    #: Longest label value the platform stores; longer values are truncated to fit.
    max_label_value_len: Annotated[int, Field(ge=63)] = 63
    #: Most instances the platform will put in one connected group.
    link_max_members: Annotated[int, Field(ge=2)] = 9
    #: Egress the platform allows regardless of policy, as `host:port/protocol`. A task asking for
    #: no network is refused when anything here is not just cluster DNS.
    implicit_egress: tuple[str, ...] = ()
    #: Resolver addresses the platform's own DNS uses; only TCP/UDP 53 to these may be implicit.
    cluster_dns: tuple[str, ...] = ()

    @field_validator("cluster_dns")
    @classmethod
    def _cluster_dns(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(cluster_dns_address(ip) for ip in value)


class Probe(_Model):
    image: str = ""
    privileged_image: str = ""
    total_timeout_s: PositiveFloat = 3600.0
    cleanup_timeout_s: PositiveFloat = 180.0
    external_targets: tuple[ProbeTarget, ...] = ()
    dns_name: str = ""

    @field_validator("image", "privileged_image")
    @classmethod
    def _image(cls, value: str) -> str:
        if value and not re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", value):
            raise ValueError("probe images must be pinned repo@sha256:<64 lowercase hex> references")
        return value


class RuntimeLayerBinding(_Model):
    """Location of one agent runtime layer on its storage root; Flotilla mounts it read-only, nothing more.

    `local_root` is an optional host copy for consumers that want one; Flotilla never reads it.
    """

    platform_root: str = Field(min_length=1)
    #: Absolute when given: a spec outlives the directory it was written in.
    local_root: Path | None = None


class AgentRuntime(_Model):
    """Typed agent runtime bindings: which layers must exist stays the consumer's contract.

    Flotilla validates the shape, layer names and that `input` names a declared read-only root;
    it does not interpret layer names, count layers, or learn anything about the agent.
    """

    input: str | None = None  # name of the [inputs.<name>] root holding the layers; None means the work root
    layers: dict[str, RuntimeLayerBinding] = Field(default_factory=dict)


class PlatformConfig(_Model):
    """One platform's configuration: the schema `from_toml` and `from_mapping` validate.

    A site writes it as a TOML file, because the file is the form a spec takes across
    processes -- `flotilla gc`, a Harbor worker, an operator's shell. A program holding
    the values constructs the model directly; nothing distinguishes the two afterwards.
    """

    backend: str = BUILTIN
    opensandbox: OpenSandbox | None = None  # built-in backend table
    backends: dict[str, dict[str, Any]] = {}  # third-party backend tables, validated by the selected backend
    storage: Storage
    # Named read-only roots for external read-only payloads (e.g. an owner's storage shared
    # read-only with this deployment, or the agent runtime layers). Launch, attempt and share
    # state always stay on `storage`.
    inputs: dict[str, Storage] = Field(default_factory=dict)
    # Typed agent runtime layer bindings (see AgentRuntime); never interpreted beyond shape and roots.
    agent_runtime: AgentRuntime | None = None
    prepare: Prepare = Prepare()
    platform: PlatformFacts = PlatformFacts()
    probe: Probe = Probe()
    share: Share = Share()
    registry: Registry = Registry()
    network: Network = Network()
    security: Security = Security()
    runtime_params: dict[str, str] = {}
    agent_overlay: AgentOverlay = AgentOverlay()
    runtime: Runtime = Runtime()
    limits: Limits = Limits()
    timeouts: Timeouts = Timeouts()
    process: Process = Process()
    transfer: Transfer = Transfer()
    reaper: Reaper = Reaper()
    resources: ResourceDefaults = ResourceDefaults()

    @model_validator(mode="after")
    def _local_roots(self) -> PlatformConfig:
        """A client-side path must be absolute: a spec outlives the directory it was written in.

        A relative one used to resolve against the deployment file's directory. Without that file
        there is no such anchor, and resolving against the working directory would make one spec
        mean different things in the client, a Harbor worker and `flotilla gc`.
        """
        relative: list[str] = []
        if self.agent_runtime is not None:
            relative += [
                f"agent_runtime.layers.{n}"
                for n, layer in self.agent_runtime.layers.items()
                if layer.local_root is not None and not layer.local_root.is_absolute()
            ]
        if relative:
            raise ValueError(f"local_root must be an absolute path: {', '.join(sorted(relative))}")
        return self

    @model_validator(mode="after")
    def _timing_against_platform(self) -> PlatformConfig:
        """Reaper timing has to fit the platform's own numbers, which `[platform]` states."""
        problems = []
        visibility = self.platform.list_visibility_s
        if not self.reaper.grace + visibility < self.reaper.gc_window:
            problems.append(
                f"requires reaper.grace + platform.list_visibility_s < reaper.gc_window ({self.reaper.grace} + "
                f"{visibility} >= {self.reaper.gc_window})"
            )
        max_ttl = self.platform.max_ttl_s
        if max_ttl is not None and self.reaper.anchor_ttl > max_ttl:
            problems.append(f"reaper.anchor_ttl {self.reaper.anchor_ttl} exceeds platform.max_ttl_s {max_ttl}")
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @model_validator(mode="before")
    @classmethod
    def _removed(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and "preparation" in data:
            raise ValueError(
                "[preparation] was removed: open no longer builds images. Move concurrency to "
                "[prepare] (the management anchor) and timeout_s to runtime.startup_timeout_s"
            )
        if isinstance(data, Mapping) and "datasets" in data:
            raise ValueError(
                "[datasets] was removed: task files are read from the task directory the run names and "
                "uploaded into each sandbox, so nothing is published or mounted per dataset. Pass the "
                "task directory (or dataset root) to the run or `flotilla inspect` instead"
            )
        if isinstance(data, Mapping) and "voyager" in data:
            raise ValueError(
                "[voyager] was replaced by the typed [agent_runtime] section: move runtime layer bindings to "
                "[agent_runtime.layers.<name>] with `input` naming an [inputs.<name>] root; agent identity and "
                "runtime paths belong to the consumer, not the deployment"
            )
        return data

    @model_validator(mode="after")
    def _local(self) -> PlatformConfig:
        for name in self.inputs:
            check_root_name(name)
            if name == WORK_ROOT:
                raise ValueError(f"[inputs.{WORK_ROOT}] is reserved for [storage]")
        if self.agent_runtime is not None:
            for name in self.agent_runtime.layers:
                check_root_name(name)
            selected = self.agent_runtime.input
            if selected is not None and selected not in self.inputs:
                raise ValueError(f"agent_runtime.input names no [inputs.{selected}]")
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

    def image_configs(self) -> ImageConfigSource:
        """Where compose reads each image's config from, as the selected backend provides it.

        Flotilla builds no image, so an image's `Entrypoint`, `Cmd`, `WorkingDir` and `User` have
        to come from somewhere a sandbox creation can use: the built-in backend reads them from
        the registry; a backend with its own image store reads them its own way.
        """
        return backend_of(self.backend).image_configs(self.backend_settings, self)

    def plan_for(self, task: HarborTask, task_dir: Path, configs: ImageConfigSource) -> TrialPlan:
        """Resolve one task from `task_dir` into the plan `open` would run, under this deployment's shape.

        The one place a task directory becomes a trial plan: `Deployment.plan_environment`, the
        harbor adapter and `flotilla inspect` all land here, so a task that plans for one
        plans for all of them. What one run decides -- resource overrides, external and workspace
        mounts -- is not folded in; `flotilla.runtime.client.with_options` applies it, both to a
        plan resolved here and inside `open`.

        Reads image configs through `configs` and nothing else remote. Pure otherwise, and
        synchronous, so a caller can plan a whole dataset before spending a sandbox on any of it.
        """
        from flotilla.compose.plan_task import AgentOverlay as TaskOverlay
        from flotilla.compose.plan_task import plan_task

        declared = {name: svc.resources for name, svc in task.project.services.items()}
        overlay = self.agent_overlay
        return plan_task(
            task,
            task_dir,
            configs=configs,
            resources=self.resources.for_services(task.name, declared),
            overlay=TaskOverlay(
                env=overlay.env,
                services=None if overlay.services is None else frozenset(overlay.services),
            ),
        )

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
            inbound_isolation=True,
            external_forms=frozenset({"none", "any", "allowlist"}),
            implicit_egress=facts.implicit_egress,
            shared_volume=True,
            volume_file=True,
            privileged_runtime=True,
            devices=frozenset(DEVICES),
            cluster_dns=facts.cluster_dns,
            sandbox_ingress=True,
            readonly_rootfs=True,
            native_tmpfs=True,
            shm_size=True,
        )
        return backend_of(self.backend).capabilities(self.backend_settings, self, caps)

    def management_capabilities(self) -> Capabilities:
        """A bounded management client, NOT a capability report usable by normal tasks."""
        return Capabilities(
            max_label_value_len=63,
            list_visibility_s=self.platform.list_visibility_s,
            max_ttl_seconds=None,
            link=False,
            link_udp=False,
            link_max_members=1,
            inbound_isolation=False,
            external_forms=frozenset(),
            implicit_egress=(),
            shared_volume=False,
            volume_file=False,
            privileged_runtime=False,
            devices=frozenset(),
        )

    def probe_settings(self) -> ProbeSettings:

        if not self.probe.image:
            raise ConfigError(["probe.image must be a pinned image reference"])
        return ProbeSettings(
            **self.probe.model_dump(exclude={"external_targets"}),
            external_targets=tuple(ExternalTarget(**t.model_dump()) for t in self.probe.external_targets),
            share_release=self.share.release,
            endpoint=self.backend_settings.endpoint,
            create_timeout_s=self.timeouts.create,
            ttl_s=self.reaper.trial_ttl,
            anchor_ttl_s=self.reaper.anchor_ttl,
            list_visibility_s=self.platform.list_visibility_s,
            test_external_any=self.network.external == "any",
        )

    def filesystem_settings(self) -> FilesystemSettings:
        return FilesystemSettings(self.opensandbox_settings().filesystem_protocol)

    def credential(self, environ: Mapping[str, str] | None = None) -> str:
        """Read the platform credential from the environment; the error names only the variable."""
        env = os.environ if environ is None else environ
        name = self.backend_settings.credential_env
        value = env.get(name, "")
        if not value:
            raise ConfigError([f"environment variable {name} is not set (platform credential)"])
        return value

    def build_platform(
        self, *, clock: Clock, caps: Capabilities, command_gate: Callable[[], Awaitable[None]] | None = None
    ) -> Platform:
        """Construct the selected backend's platform client; the caller owns it and calls `aclose()`."""
        return backend_of(self.backend).build(
            self.backend_settings, self, clock=clock, credential=self.credential(), caps=caps, command_gate=command_gate
        )

    def check_isolation(self, evidence: IsolationEvidence) -> None:
        """What `flotilla probe` measured, against what this deployment accepts missing.

        This runs where the probe runs, not at client start: the evidence is values in memory, and
        a client in another process has no way to re-derive them. So isolation is a step an
        operator takes against a deployment, and its result is this call's exit status.
        """
        problems: list[str] = []
        gaps: set[str] = set(evidence.gaps())
        accepted: set[str] = set(self.security.accept_insecure)
        for name in sorted(gaps - accepted):
            problems.append(
                f"deployment did not demonstrate isolation property {name} "
                f"({getattr(evidence, name).observed or 'not measured'}); "
                "accept it explicitly in security.accept_insecure to run anyway"
            )
        for name in sorted(accepted - gaps):
            logging.getLogger(__name__).warning("Unused security waiver: %s", name)
        if not evidence.cleanup.held:
            problems.append(f"probe could not confirm cleanup: {evidence.cleanup.observed or 'not measured'}")

        form = self.network.policy().mode
        if form != "none" and form not in evidence.external_forms:
            problems.append(
                f"network.external form {form} was not exercised; probe observed {sorted(evidence.external_forms)}"
            )

        if problems:
            raise ConfigError(problems)

    def anchor_settings(self, *, workspace: bool = False) -> AnchorSettings:
        if not self.reaper.anchor_image:
            raise ConfigError(["reaper.anchor_image is not set"])
        settings = AnchorSettings(
            image=self.reaper.anchor_image,
            ttl_s=self.reaper.anchor_ttl,
            renew_interval_s=self.reaper.renew_interval,
            grace_s=self.reaper.grace,
            external=self.prepare.management_network.policy() if workspace else ExternalPolicy(mode="none"),
            management_mounts=self.prepare.management_mounts if workspace else (),
            management_env=dict(self.prepare.management_env) if workspace else {},
            profile=self.prepare.management_profile if workspace else "default",
            inputs=tuple(sorted(self.inputs)),
            concurrency=self.limits.anchor_concurrency,
        )
        if workspace and self.prepare.management_resources is not None:
            settings = replace(settings, resources=Resources(**self.prepare.management_resources.model_dump()))
        return settings

    def reaper_settings(self) -> ReaperSettings:
        return ReaperSettings(
            create_rate=self.limits.create_rate,
            create_concurrency=self.limits.create_concurrency,
            create_request_timeout_s=self.timeouts.create_request,
            close_timeout_s=self.timeouts.close,
        )

    def trial_settings(self) -> TrialSettings:
        t = self.timeouts
        return TrialSettings(
            share_release=self.share.release,
            external=self.network.policy(),
            ttl_s=self.reaper.trial_ttl,
            create_timeout_s=t.create,
            pending_timeout_s=t.pending,
            address_timeout_s=t.address,
            wire_timeout_s=t.wire,
            hosts_timeout_s=t.hosts,
            upload_timeout_s=t.upload,
            scratch_dir=self.transfer.scratch_dir,
            prepare_timeout_s=t.prepare,
            start_max_s=t.start_max,
            process_poll_s=self.process.poll_interval,
        )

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
        e = self.opensandbox_settings().execd
        return ExecdSettings(protocol=e.protocol, output_limit_bytes=self.runtime.exec_output_limit_bytes)


def _as_network(target: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    try:
        return ipaddress.ip_network(target, strict=False)
    except ValueError:
        return None


_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def _is_hostname(target: str) -> bool:
    """Domain name (optional leading `*.` wildcard): valid DNS labels, at least two, a non-numeric TLD (rejects
    partial IPs like `1.2.3`), and two labels after the wildcard (`*.com` would allow a whole TLD)."""
    name = target.removeprefix("*.")
    labels = name.split(".")
    if len(name) > 253 or len(labels) < 2 or labels[-1].isdigit():
        return False
    return all(_LABEL.fullmatch(label) for label in labels)


def platform_key(value: str, storage: StorageSettings) -> str:
    """Map an explicit host path or PVC identity to a storage key; never guess a mount prefix."""
    if storage.volumes == "host":
        if value.startswith("pvc:"):
            raise ValueError("host storage requires an explicit host path, not a PVC identity")
        if not value.startswith("/"):
            key = value
        elif not storage.host_path.startswith("/"):
            raise ValueError(
                "storage host path is a platform identifier, not a filesystem path; use a relative platform root"
            )
        else:
            root, path = PurePosixPath(storage.host_path, storage.root_subpath), PurePosixPath(value)
            if str(path) != value or ".." in path.parts:
                raise ValueError("noncanonical platform root")
            try:
                key = str(path.relative_to(root))
            except ValueError as exc:
                raise ValueError("platform root is outside configured host storage") from exc
    elif value.startswith("pvc:"):
        prefix = f"pvc:{storage.claim_name}/" + (storage.root_subpath + "/" if storage.root_subpath else "")
        if not value.startswith(prefix):
            raise ValueError("platform root is outside configured PVC storage")
        key = value[len(prefix) :]
    else:
        raise ValueError("PVC storage requires an explicit pvc:<claim>/<subpath>/... platform root")
    key = relative_path(key)
    if key.split("/")[0] in RESERVED:
        raise ValueError("a platform root cannot overlap runtime or shared-tools storage")
    return key


__all__ = ["ConfigError", "PlatformConfig"]


class OpenSandboxBackend:
    """The built-in backend, configured by `[opensandbox]`. Satisfies `flotilla.backends.Backend`."""

    settings_model: type[BackendSettings] = OpenSandbox

    def check(self, settings: OpenSandbox, cfg: PlatformConfig) -> list[str]:
        problems = []
        if cfg.prepare.management_profile == "management" and not settings.management_extensions:
            problems.append("prepare.management_profile = management requires opensandbox.management_extensions")
        net = settings.network
        external = cfg.network.external
        if net.ingress == "sandbox" and net.link != "sandbox":
            problems.append("ingress = sandbox requires link = sandbox")
        narrow = () if external == "any" else external
        if net.link == "cidr" and not net.sandbox_cidrs:
            problems.append("opensandbox.network.link = cidr requires sandbox_cidrs")
        if net.link == "sandbox" and external == "any":
            problems.append("link = sandbox supports only external = [] or an allowlist, not external = any")
        if net.link == "cidr" and external == "any" and not net.platform_cidrs:
            problems.append("network.external = any requires opensandbox.network.platform_cidrs")
        if net.link == "cidr" and any(_as_network(t) for t in narrow) and not net.sandbox_cidrs:
            problems.append("network.external with CIDRs requires opensandbox.network.sandbox_cidrs")
        return problems

    def capabilities(self, settings: OpenSandbox, cfg: PlatformConfig, caps: Capabilities) -> Capabilities:
        caps = replace(caps, sandbox_ingress=caps.sandbox_ingress and settings.network.ingress == "sandbox")
        caps = FilesystemSettings(settings.filesystem_protocol).capabilities(caps)
        # The platform contract refuses tmpfsMounts under the kata and sysbox runtimes, and this
        # table's runtimeClassName is the runtime every non-privileged instance gets.
        runtime = str(settings.extensions.get("runtimeClassName", "")).lower()
        family = runtime.replace("/", "-").partition("-")[0]
        if family in ("kata", "sysbox"):
            caps = replace(caps, native_tmpfs=False)
        return caps

    def image_configs(self, settings: OpenSandbox, cfg: PlatformConfig) -> ImageConfigSource:
        return ImageConfigs(credentials=cfg.registry.credentials(), store=cfg.registry.config_cache)

    def build(
        self,
        settings: OpenSandbox,
        cfg: PlatformConfig,
        *,
        clock: Clock,
        credential: str,
        caps: Capabilities,
        command_gate: Callable[[], Awaitable[None]] | None = None,
    ) -> Platform:
        return build_opensandbox(
            endpoint=settings.endpoint,
            credential=credential,
            clock=clock,
            settings=cfg.network_settings(),
            storage=cfg.storage_settings(),
            inputs=cfg.input_settings(),
            caps=caps,
            execd=cfg.execd_settings(),
            filesystem=cfg.filesystem_settings(),
            command_gate=command_gate,
            extensions=settings.extensions,
            create_fields=settings.create_fields,
            group_extension=settings.group_extension,
            privileged_extensions=settings.privileged_extensions,
            management_extensions=settings.management_extensions,
            create_timeout_s=cfg.timeouts.create_request,
            max_connections=settings.max_connections,
        )


_BACKEND_NAME = re.compile(r"[a-z][a-z0-9_-]*")

#: The in-tree backend table: registering a backend means adding it here.
BACKENDS: dict[str, Backend[Any]] = {BUILTIN: OpenSandboxBackend()}


def backend_of(name: str) -> Backend[Any]:
    """Look a backend up in `BACKENDS`, the whole discovery mechanism."""
    if not _BACKEND_NAME.fullmatch(name):
        raise ValueError(f"backend must match [a-z][a-z0-9_-]*: {name!r}")
    if (found := BACKENDS.get(name)) is None:
        raise ValueError(f"unknown backend {name!r}; in-tree: {', '.join(sorted(BACKENDS))}")
    return found
