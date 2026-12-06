"""The backend protocol, capabilities, and injected clock contract.

`Platform` is the union of four boundaries, each a protocol in its own module: `Lifecycle` (`lifecycle.py`),
`Execution` (`execution.py`), `Files` (`files.py`) and `Network` (`network.py`); the `Clock` seam lives in
`clock.py`. The value objects and error categories the protocols use live in `flotilla.models.platform` and
`flotilla.models.filesystem`. All of it is re-exported here, so the core and the backends import what they
need from this one module.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from flotilla.models.filesystem import (
    NO_FILESYSTEM_LIMITS as NO_FILESYSTEM_LIMITS,
)
from flotilla.models.filesystem import (
    RESERVED_MOUNTS as RESERVED_MOUNTS,
)
from flotilla.models.filesystem import (
    FilesystemLimits as FilesystemLimits,
)
from flotilla.models.filesystem import (
    FilesystemState as FilesystemState,
)
from flotilla.models.filesystem import (
    TmpfsMount as TmpfsMount,
)
from flotilla.models.filesystem import (
    overlaps as overlaps,
)
from flotilla.models.filesystem import (
    validate_mounts as validate_mounts,
)
from flotilla.models.platform import (
    DEVICES as DEVICES,
)
from flotilla.models.platform import (
    TASK_DEVICE_PATHS as TASK_DEVICE_PATHS,
)
from flotilla.models.platform import (
    WORK_ROOT as WORK_ROOT,
)
from flotilla.models.platform import (
    CommandBusy as CommandBusy,
)
from flotilla.models.platform import (
    Device as Device,
)
from flotilla.models.platform import (
    ErrorCategory as ErrorCategory,
)
from flotilla.models.platform import (
    ExecAttempt as ExecAttempt,
)
from flotilla.models.platform import (
    ExecOutcomeUnknown as ExecOutcomeUnknown,
)
from flotilla.models.platform import (
    ExecResult as ExecResult,
)
from flotilla.models.platform import (
    ExternalPolicy as ExternalPolicy,
)
from flotilla.models.platform import (
    FlotillaError as FlotillaError,
)
from flotilla.models.platform import (
    InstanceHandle as InstanceHandle,
)
from flotilla.models.platform import (
    InstanceSpec as InstanceSpec,
)
from flotilla.models.platform import (
    InstanceState as InstanceState,
)
from flotilla.models.platform import (
    InstanceStatus as InstanceStatus,
)
from flotilla.models.platform import (
    ProcessSpec as ProcessSpec,
)
from flotilla.models.platform import (
    ProcessStatus as ProcessStatus,
)
from flotilla.models.platform import (
    Resources as Resources,
)
from flotilla.models.platform import (
    Sandbox as Sandbox,
)
from flotilla.models.platform import (
    SecurityOptions as SecurityOptions,
)
from flotilla.models.platform import (
    SharedVolume as SharedVolume,
)
from flotilla.models.platform import (
    Stage as Stage,
)
from flotilla.models.platform import (
    StorageRoot as StorageRoot,
)
from flotilla.models.platform import (
    TaskDevice as TaskDevice,
)
from flotilla.models.platform import (
    Topology as Topology,
)
from flotilla.models.platform import (
    at_stage as at_stage,
)
from flotilla.models.platform import (
    check_root_name as check_root_name,
)
from flotilla.models.platform import (
    refused_before_effect as refused_before_effect,
)
from flotilla.platform.clock import (
    Clock as Clock,
)
from flotilla.platform.execution import (
    Execution as Execution,
)
from flotilla.platform.files import (
    Files as Files,
)
from flotilla.platform.lifecycle import (
    Lifecycle as Lifecycle,
)
from flotilla.platform.network import (
    Network as Network,
)
from flotilla.platform.network import (
    non_dns_egress,
)

# Capability declaration


@dataclass(frozen=True)
class Capabilities:
    """Capability report from the deployment (produced by `flotilla probe`), loaded at provider `start`.

    Fields map one-to-one to the capabilities in `Platform_Requirements.md`, not to any platform field.
    Only capabilities the first interface version uses are included; the report may record more for evaluation.
    """

    # Lifecycle
    max_label_value_len: int
    list_visibility_s: float
    max_ttl_seconds: int | None
    # Intra-group linking and inbound isolation
    link: bool
    link_udp: bool
    link_max_members: int
    inbound_isolation: bool  # security
    # External egress
    external_forms: frozenset[str]  # subset of {"none", "any", "allowlist"}
    implicit_egress: tuple[str, ...]
    # Shared storage
    shared_volume: bool
    # Optional runtimes
    privileged_runtime: bool
    devices: frozenset[str]  # subset of `Device`
    cluster_dns: tuple[str, ...] = ()  # explicitly declared resolver IPs; only TCP/UDP 53 may be implicit
    sandbox_ingress: bool = False  # backend configured to enforce ingress using sandbox identity rules
    readonly_rootfs: bool = False
    native_tmpfs: bool = False
    shm_size: bool = False  # explicit `/dev/shm` size per instance
    container_security: bool = False  # per-instance capability, privilege, seccomp, group, ulimit and pids limits
    filesystem_limits: FilesystemLimits = NO_FILESYSTEM_LIMITS
    # Per-instance create fields: a backend opts in only when it maps the request onto its wire format.
    storage_limit: bool = False
    gpus: bool = False
    gpu_types: bool = False
    tpu: bool = False
    supported_os: frozenset[str] = frozenset({"linux"})

    def require_filesystem(
        self,
        readonly_rootfs: bool,
        tmpfs_mounts: tuple[TmpfsMount, ...],
        *,
        privileged: bool = False,
        memory: str | None = None,
        volume_paths: tuple[str, ...] = (),
        shm_size_bytes: int | None = None,
        framework_tmpfs: tuple[TmpfsMount, ...] = (),
    ) -> None:
        if readonly_rootfs and not self.readonly_rootfs:
            raise ValueError("deployment does not support readonly_rootfs")
        if readonly_rootfs and not self.native_tmpfs:
            # The framework's own /.flotilla (BusyBox, transfer scratch) is a tmpfs on a read-only root.
            raise ValueError("readonly_rootfs requires native_tmpfs for the framework's /.flotilla")
        if tmpfs_mounts and not self.native_tmpfs:
            raise ValueError("deployment does not support native_tmpfs; directory emulation is not supported")
        if shm_size_bytes is not None and not self.shm_size:
            raise ValueError("deployment does not support shm_size")
        if readonly_rootfs and privileged:
            raise ValueError("readonly_rootfs cannot be combined with privileged")
        if tmpfs_mounts and privileged:
            raise ValueError("native_tmpfs has not been verified for privileged runtimes")
        if shm_size_bytes is not None and privileged:
            raise ValueError("shm_size has not been verified for privileged runtimes")
        validate_mounts(
            tmpfs_mounts,
            volume_paths,
            limits=self.filesystem_limits,
            memory=memory,
            shm_size_bytes=shm_size_bytes,
            framework=framework_tmpfs,
        )

    @property
    def supports_no_network(self) -> bool:
        return "none" in self.external_forms and not non_dns_egress(self.implicit_egress, self.cluster_dns)

    @property
    def supports_network_none(self) -> bool:
        return self.supports_no_network and (self.inbound_isolation or self.sandbox_ingress)


# Platform interface


@runtime_checkable
class Platform(Lifecycle, Execution, Files, Network, Protocol):
    """The union of the four boundaries a backend implements: `Lifecycle`, `Execution`, `Files` and `Network`.

    All core calls to the platform go through this protocol. See `docs/Writing_a_Backend.md` for the contract.
    """

    caps: Capabilities
