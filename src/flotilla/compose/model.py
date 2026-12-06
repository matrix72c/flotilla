"""Immutable value types for parsed Compose projects and image metadata."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from flotilla.models.filesystem import TmpfsMount
from flotilla.models.platform import NO_SECURITY, EnvironmentRequirements, SecurityOptions, TaskDevice

Kind = Literal["note", "reject", "unimplemented"]
Condition = Literal["service_started", "service_healthy", "service_completed_successfully"]

MAIN = "main"  # Harbor's agent service name (kept alive)


@dataclass(frozen=True)
class Finding:
    """Classification of a non-implemented field. `path` is the field path, e.g. `services.target.read_only`."""

    path: str
    kind: Kind
    reason: str


@dataclass(frozen=True)
class Healthcheck:
    """`test` normalized to argv: `CMD` as-is, `CMD-SHELL` as `["/bin/sh","-c",...]`. Durations in seconds."""

    test: tuple[str, ...]
    interval_s: float = 30.0
    timeout_s: float = 30.0
    retries: int = 3
    start_period_s: float = 0.0
    start_interval_s: float = 5.0


@dataclass(frozen=True)
class Dependency:
    condition: Condition = "service_started"
    required: bool = True


@dataclass(frozen=True)
class NetworkAttachment:
    aliases: tuple[str, ...] = ()
    addresses: tuple[str, ...] = ()  # `ipv4_address`, `ipv6_address`


@dataclass(frozen=True)
class VolumeMount:
    """A volume reference (long syntax). For `kind="volume"`, `source` is a top-level named volume; for
    `kind="bind"`, a path relative to the environment directory."""

    kind: Literal["volume", "bind"]
    source: str
    target: str
    read_only: bool = False


@dataclass(frozen=True)
class Service:
    name: str
    image: str | None = None
    command: tuple[str, ...] | None = None
    entrypoint: tuple[str, ...] | None = None
    environment: Mapping[str, str] = field(default_factory=dict)
    working_dir: str | None = None
    user: str | None = None
    healthcheck: Healthcheck | None = None
    healthcheck_disabled: bool = False  # `disable: true` or `test: [NONE]`: image HEALTHCHECK is also ignored
    depends_on: Mapping[str, Dependency] = field(default_factory=dict)
    networks: Mapping[str, NetworkAttachment] = field(default_factory=dict)  # empty = network_mode: none
    volumes: tuple[VolumeMount, ...] = ()
    tmpfs: tuple[TmpfsMount, ...] = ()
    shm_size_bytes: int | None = None
    readonly_rootfs: bool = False
    restart: str = "no"
    stop_signal: str = "SIGTERM"
    stop_grace_s: float = 10.0
    privileged: bool = False
    devices: frozenset[TaskDevice] = frozenset()  # run on the privileged runtime
    security: SecurityOptions = NO_SECURITY
    container_name: str | None = None
    hostname: str | None = None
    tty: bool = False
    stdin_open: bool = False
    memswap_limit: int | None = None
    dns: tuple[str, ...] = ()
    dns_search: tuple[str, ...] = ()
    dns_opt: tuple[str, ...] = ()
    sysctls: Mapping[str, str] = field(default_factory=dict)
    extra_hosts: Mapping[str, str] = field(default_factory=dict)  # name -> literal address
    udp_ports: tuple[int, ...] = ()
    resources: Mapping[str, str] = field(default_factory=dict)
    requirements: EnvironmentRequirements = field(default_factory=EnvironmentRequirements)


@dataclass(frozen=True)
class NetworkDef:
    internal: bool = False
    ipam: Mapping[str, Any] | None = None  # None is the default: addresses the backend assigns


@dataclass(frozen=True)
class VolumeDriver:
    """A named volume's `driver` and `driver_opts`, when it asks for more than the default local driver."""

    driver: str
    options: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Project:
    """A task's normalized Compose project, as resolved by the official Compose config adapter."""

    services: Mapping[str, Service]
    networks: Mapping[str, NetworkDef]
    volumes: frozenset[str]  # top-level named volumes
    findings: tuple[Finding, ...] = ()
    volume_drivers: Mapping[str, VolumeDriver] = field(default_factory=dict)

    @property
    def rejected(self) -> bool:
        return any(f.kind != "note" for f in self.findings)


@dataclass(frozen=True)
class ImageMeta:
    """Image metadata (the Config part of `docker image inspect`, with USER resolved to numbers)."""

    entrypoint: tuple[str, ...] | None = None
    cmd: tuple[str, ...] | None = None
    uid: int = 0
    gid: int = 0
    workdir: str = "/"
    env: Mapping[str, str] = field(default_factory=dict)
    healthcheck: Healthcheck | None = None
    non_root_image_user: str | None = None
