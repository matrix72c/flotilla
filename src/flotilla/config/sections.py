"""The `[section]` tables of a deployment file: one model each, with their own validation."""

from __future__ import annotations

import ipaddress
import os
import posixpath
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from flotilla.capabilities import ExternalTarget
from flotilla.core.anchor import EXPIRY_MARGIN_S, AnchorSettings
from flotilla.models.platform import cpu, memory
from flotilla.platform.base import RESERVED_MOUNTS, ExternalPolicy, InstanceProfile, Resources, SharedVolume, overlaps
from flotilla.platform.network import cluster_dns_address
from flotilla.platform.opensandbox.storage import StorageSettings, check_claim_name, check_host_path, check_root_subpath
from flotilla.share.release import BUILTIN_RELEASE, BUILTIN_RELEASE_SHA256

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
