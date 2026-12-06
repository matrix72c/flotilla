"""The backend protocol, capabilities, and injected clock contract.

`Platform` is the union of four boundaries, each a protocol in its own module: `Lifecycle` (`lifecycle.py`),
`Execution` (`execution.py`), `Files` (`files.py`) and `Network` (`network.py`); the `Clock` seam lives in
`clock.py`. The value objects and error categories the protocols use live in `flotilla.models.platform` and
`flotilla.models.filesystem`. All of it is re-exported here, so the core and the backends import what they
need from this one module.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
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
    SECURITY_OPTIONS as SECURITY_OPTIONS,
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
    LinkNetwork as LinkNetwork,
)
from flotilla.models.platform import (
    MainProcess as MainProcess,
)
from flotilla.models.platform import (
    MainState as MainState,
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
    SecurityOption as SecurityOption,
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
from flotilla.platform.fileroot import (
    FileRoot as FileRoot,
)
from flotilla.platform.fileroot import (
    FileStat as FileStat,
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

# Capability declaration


def no_combination_limits(sandbox: Sandbox) -> Iterable[str]:
    return ()


@dataclass(frozen=True)
class Capabilities:
    """What a deployment may be asked for, built by `PlatformConfig.platform_capabilities`.

    Everything a platform either does or refuses is assumed available: asking and being refused is a
    better error than a report that was accurate last month. The values that cannot work that way are the
    `[platform]` facts, numbers a request has to be built around.
    """

    # Lifecycle
    max_label_value_len: int
    list_visibility_s: float
    max_ttl_seconds: int | None
    # Intra-group linking
    link: bool
    link_udp: bool
    link_max_members: int
    # External egress
    external_forms: frozenset[str]  # subset of {"none", "any", "allowlist"}
    # Shared storage
    shared_volume: bool
    # Security
    privileged: bool
    devices: frozenset[str]  # subset of `Device`, each declared on its own
    readonly_rootfs: bool = False
    native_tmpfs: bool = False
    shm_size: bool = False  # explicit `/dev/shm` size per instance
    security: frozenset[SecurityOption] = frozenset()  # each security option the backend applies per instance
    filesystem_limits: FilesystemLimits = NO_FILESYSTEM_LIMITS
    #: What this backend cannot combine, though it supports each request alone: one message per conflict.
    combination_errors: Callable[[Sandbox], Iterable[str]] = no_combination_limits
    # Per-instance create fields: a backend opts in only when it maps the request onto its wire format.
    storage_limit: bool = False
    gpus: bool = False
    gpu_types: bool = False
    tpu: bool = False
    supported_os: frozenset[str] = frozenset({"linux"})

    # Process and identity. A Compose user override does not change the image entrypoint identity.
    non_root_image_user: bool = False
    hostname: bool = False
    tty: bool = False
    stdin_open: bool = False
    # Other Compose requests
    memswap_limit: bool = False
    sysctls: bool = False  # namespaced keys
    dns: bool = False  # `dns`, `dns_search`, `dns_opt`
    static_ip: bool = False
    ipam: bool = False  # a network's own subnets, ranges or gateways
    volume_driver: bool = False  # a named volume's driver and driver options

    #: Restarts a main process by its Compose `restart` policy. Without it, a main process that exits the way
    #: Docker would restart voids the run.
    restart: bool = False
    #: `stop` sends the main process's `stop_signal`; without it the backend stops it its own way within the grace.
    stop_signal: bool = False
    # Capabilities the instance must retain for uploads with a non-root owner.
    file_owner_needs: frozenset[str] = frozenset()
    #: The largest file, or fetched tree archive, one file operation carries; None is no limit.
    max_transfer_bytes: int | None = None

    def require_filesystem(
        self,
        readonly_rootfs: bool,
        tmpfs_mounts: tuple[TmpfsMount, ...],
        *,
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
        validate_mounts(
            tmpfs_mounts,
            volume_paths,
            limits=self.filesystem_limits,
            memory=memory,
            shm_size_bytes=shm_size_bytes,
            framework=framework_tmpfs,
        )


# Platform interface


@runtime_checkable
class Platform(Lifecycle, Execution, Files, Network, Protocol):
    """The union of the four boundaries a backend implements: `Lifecycle`, `Execution`, `Files` and `Network`.

    All core calls to the platform go through this protocol. See `docs/Writing_a_Backend.md` for the contract.
    """

    caps: Capabilities
