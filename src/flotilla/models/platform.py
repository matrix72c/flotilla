"""Value objects and error categories of the platform contract, without the behavior.

Everything here is pure data plus construction checks: creation parameters, instance
handles and states, execution results, and the error classification callers use to
decide retries. `flotilla.platform` keeps the Platform and Clock protocols and the
`Capabilities` declaration; `flotilla.platform.base` re-exports these names, so backends may
keep importing from there.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Literal

from flotilla.models.filesystem import FilesystemState, TmpfsMount

# Error classification


class ErrorCategory(StrEnum):
    """Error category; the core uses it to decide retries and the `retryable` reported to callers.

    The first 6 are categories backends map platform errors to; `LOST` and `SERVICE` are decided by the core at
    runtime: `LOST` is an infrastructure failure after readiness (retryable), `SERVICE` is the task's own fault --
    service start failure, health check failure or a one-shot service exiting non-zero (not retryable).
    `SERVICE` (category) and `FlotillaError.service` (service name) are different things.
    """

    RATE_LIMITED = "rate_limited"
    CAPACITY = "capacity"
    TRANSIENT = "transient"
    IMAGE = "image"
    INVALID = "invalid"
    NOT_FOUND = "not_found"
    LOST = "lost"
    SERVICE = "service"


# Trial stage labels.
Stage = Literal["prepare", "create", "connect", "upload", "start", "run"]


class InstanceStatus(StrEnum):
    """Normalized instance status. Backends map native platform states here; the native string goes in `reason`.

    The core only understands these semantic states and never relies on platform spellings (waiting for
    `RUNNING`, judging `lost`): `PENDING` cannot run commands yet; `RUNNING` can run commands; `TERMINAL` has
    ended (failed, exited, or deleting) and never returns to `RUNNING`; `UNKNOWN` the backend cannot normalize
    (including states the platform adds later), which the core treats as unhealthy.
    """

    PENDING = "pending"
    RUNNING = "running"
    TERMINAL = "terminal"
    UNKNOWN = "unknown"


class FlotillaError(Exception):
    """Base flotilla error, carrying `stage` / `category` / `retryable`.

    `stage` is the trial stage a failure is attributed to. Backends and file roots raise without one (`None`):
    they do not know which stage a call belongs to, so the core sets it with `at_stage` where it makes the call.
    `retryable` does not mean commands with side effects may be replayed.
    """

    def __init__(
        self,
        message: str,
        *,
        stage: Stage | None = None,
        category: ErrorCategory,
        retryable: bool,
        service: str | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.category = category
        self.retryable = retryable
        self.service = service


def at_stage(exc: FlotillaError, stage: Stage) -> FlotillaError:
    """Attribute a failure to the trial's `stage` when nothing has yet.

    Sets `stage` in place and returns the same error, so the class and the extra attributes of a subclass
    survive; an error the core already attributed keeps its stage.

    Usage: `raise at_stage(exc, "create") from exc`.
    """
    if exc.stage is None:
        exc.stage = stage
    return exc


class CommandBusy(FlotillaError):
    """The exec channel explicitly rejected a command before accepting it. No automatic replay."""

    def __init__(self, message: str):
        super().__init__(message, category=ErrorCategory.TRANSIENT, retryable=True)


def refused_before_effect(exc: FlotillaError) -> bool:
    """The channel rejected the request before it took effect: nothing ran, the outcome is known.

    Covers the busy rejection and the quota/rate refusals. A request that failed any other way after being sent
    may have taken effect.
    """
    return isinstance(exc, CommandBusy) or exc.category in (
        ErrorCategory.RATE_LIMITED,
        ErrorCategory.CAPACITY,
    )


class ExecOutcomeUnknown(FlotillaError):
    """Execution may have taken effect. Never turn this into reward or replay it."""

    def __init__(self, message: str, *, stdout: bytes = b"", stderr: bytes = b"", command_id: str | None = None):
        super().__init__(message, category=ErrorCategory.TRANSIENT, retryable=False)
        self.stdout = stdout
        self.stderr = stderr
        self.command_id = command_id


# Creation parameters and value objects


@dataclass(frozen=True)
class TpuRequest:
    type: str
    topology: str


@dataclass(frozen=True)
class EnvironmentRequirements:
    """Task requirements on the main sandbox, independent of deployment CPU and memory defaults."""

    storage_mb: int | None = None
    gpus: int | None = None
    gpu_types: tuple[str, ...] = ()
    tpu: TpuRequest | None = None
    os: str = "linux"


@dataclass(frozen=True)
class Resources:
    """CPU / memory limits, passed to the platform verbatim without conversion."""

    cpu: str  # e.g. "2", "0.5"
    memory: str  # e.g. "4Gi"


def cpu(value: object) -> str:
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("CPU must be a positive number") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError("CPU must be a positive finite number")
    # `str()` of a normalized whole number is exponent notation (`10` -> `1E+1`); a resource limit is a plain decimal.
    return format(number.normalize(), "f")


def memory(value: object) -> str:
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([kmgtKMGT](?:[iI]?[bB]?)?)?", str(value))
    if match is None or Decimal(match[1]) <= 0:
        raise ValueError("memory must be a positive byte count or K/M/G/T quantity")
    suffix = (match[2] or "").upper()
    # Compose k/m/g are binary units; emit an unambiguous backend quantity.
    return match[1] + (suffix[0] + "i" if suffix else "")


#: Which configured storage root a volume key is relative to: `"work"` (the writable `[storage]` root: launches,
#: share) or the name of a read-only `[inputs.<name>]` root (published task releases, external read-only payloads).
StorageRoot = str
WORK_ROOT = "work"
_ROOT_NAME = re.compile(r"[a-z][a-z0-9_-]{0,62}")


def check_root_name(name: str) -> None:
    if not isinstance(name, str) or not _ROOT_NAME.fullmatch(name):
        raise ValueError(f"storage root names are lowercase identifiers: {name!r}")


@dataclass(frozen=True)
class SharedVolume:
    """A subdirectory mount on shared storage."""

    #: Path relative to the shared root, no "..". In a `Unit` it is relative to the trial's directory
    #: (`launches/<launch>/<trial>`), which the core resolves; a storage sandbox's key is "" (the shared root itself).
    key: str
    mount_path: str
    read_only: bool
    root: StorageRoot = WORK_ROOT
    #: Every identity (`uid`, `gid`) that writes this volume, across all the instances mounting it. When the
    #: main process starts, each of them can read and write what the volume holds and create entries in it;
    #: how (mount point owner, permissions) is the backend's. Read-only mounts have none.
    writers: frozenset[tuple[int, int]] = frozenset()

    def __post_init__(self) -> None:
        check_root_name(self.root)
        if self.root != WORK_ROOT and not self.read_only:
            raise ValueError("input storage volumes must be read-only")
        if self.read_only and self.writers:
            raise ValueError("a read-only mount has no writers")


@dataclass(frozen=True)
class ExternalPolicy:
    """Egress policy of one instance toward targets outside the group: given at create, changed by `set_egress`."""

    mode: Literal["none", "any", "allowlist"]
    hosts: tuple[str, ...] = ()  # domain names
    cidrs: tuple[str, ...] = ()

    @classmethod
    def allowlist(cls, targets: Iterable[str]) -> ExternalPolicy:
        """An allowlist policy from a task's `allowed_hosts`: names and wildcards, addresses and ranges apart."""
        hosts: list[str] = []
        cidrs: list[str] = []
        for target in targets:
            (cidrs if "/" in target else hosts).append(target)
        return cls(mode="allowlist", hosts=tuple(hosts), cidrs=tuple(cidrs))


#: Egress when a task declares nothing: whatever the platform allows.
ANY_EXTERNAL = ExternalPolicy(mode="any")


#: A host device a deployment may expose to a sandbox.
Device = Literal["fuse", "kvm", "tun"]
#: Every one of them. A runtime that cannot host a device refuses the create request carrying its
#: extension, so a deployment is assumed to offer all three rather than measured for them.
DEVICES: frozenset[Device] = frozenset({"fuse", "kvm", "tun"})
#: Devices a task may request, by the device node it declares.
TaskDevice = Literal["fuse", "kvm", "tun"]
TASK_DEVICE_PATHS: Mapping[str, TaskDevice] = {
    "/dev/fuse": "fuse",
    "/dev/kvm": "kvm",
    "/dev/net/tun": "tun",
}


#: Linux capabilities a task may name; `ALL` is accepted only in a drop list.
CAPABILITIES = frozenset(
    [
        "AUDIT_CONTROL",
        "AUDIT_READ",
        "AUDIT_WRITE",
        "BLOCK_SUSPEND",
        "BPF",
        "CHECKPOINT_RESTORE",
        "CHOWN",
        "DAC_OVERRIDE",
        "DAC_READ_SEARCH",
        "FOWNER",
        "FSETID",
        "IPC_LOCK",
        "IPC_OWNER",
        "KILL",
        "LEASE",
        "LINUX_IMMUTABLE",
        "MAC_ADMIN",
        "MAC_OVERRIDE",
        "MKNOD",
        "NET_ADMIN",
        "NET_BIND_SERVICE",
        "NET_BROADCAST",
        "NET_RAW",
        "PERFMON",
        "SETFCAP",
        "SETGID",
        "SETPCAP",
        "SETUID",
        "SYSLOG",
        "SYS_ADMIN",
        "SYS_BOOT",
        "SYS_CHROOT",
        "SYS_MODULE",
        "SYS_NICE",
        "SYS_PACCT",
        "SYS_PTRACE",
        "SYS_RAWIO",
        "SYS_RESOURCE",
        "SYS_TIME",
        "SYS_TTY_CONFIG",
        "WAKE_ALARM",
    ]
)
#: Per-process limits a deployment can apply, with the inclusive range of each.
ULIMIT_RANGES: Mapping[str, tuple[int, int]] = {"nofile": (1, 1_048_576), "nproc": (1, 65_536)}
PIDS_LIMIT_RANGE = (1, 65_536)
MAX_GROUP_ADD = 32
MAX_GID = 2_147_483_647
#: The security options a task may declare, each a separate deployment capability.
SecurityOption = Literal["cap_add", "cap_drop", "no_new_privileges", "seccomp", "group_add", "ulimits", "pids_limit"]
SECURITY_OPTIONS: frozenset[SecurityOption] = frozenset(
    {"cap_add", "cap_drop", "no_new_privileges", "seccomp", "group_add", "ulimits", "pids_limit"}
)


@dataclass(frozen=True)
class SecurityOptions:
    """Container hardening a task declares: capability changes, privilege and syscall filtering, groups, limits.

    Every field is a restriction or a requirement the sandbox must honor; a deployment that cannot honor one
    refuses the task at admission rather than ignoring it. Capability names are upper case without `CAP_`.
    """

    cap_drop: frozenset[str] = frozenset()  # may hold `ALL`
    cap_add: frozenset[str] = frozenset()
    no_new_privileges: bool = False
    seccomp_unconfined: bool = False
    group_add: tuple[int, ...] = ()
    ulimits: Mapping[str, int] = field(default_factory=dict)  # soft = hard
    pids_limit: int | None = None

    def __post_init__(self) -> None:
        if bad := sorted((self.cap_drop | self.cap_add) - CAPABILITIES - {"ALL"}):
            raise ValueError(f"unknown capabilities: {bad}")
        if "ALL" in self.cap_add:
            raise ValueError("cap_add cannot name ALL")
        if len(self.group_add) > MAX_GROUP_ADD or not all(0 < g <= MAX_GID for g in self.group_add):
            raise ValueError(f"group_add takes at most {MAX_GROUP_ADD} numeric gids between 1 and {MAX_GID}")
        for name, value in self.ulimits.items():
            low, high = ULIMIT_RANGES.get(name, (1, 0))
            if not low <= value <= high:
                raise ValueError(f"ulimit {name}={value} is outside the supported range")
        if self.pids_limit is not None and not PIDS_LIMIT_RANGE[0] <= self.pids_limit <= PIDS_LIMIT_RANGE[1]:
            raise ValueError("pids_limit is outside the supported range")

    @property
    def options(self) -> frozenset[SecurityOption]:
        """The options this declares, by the capability each needs."""
        declared: dict[SecurityOption, object] = {
            "cap_add": self.cap_add,
            "cap_drop": self.cap_drop,
            "no_new_privileges": self.no_new_privileges,
            "seccomp": self.seccomp_unconfined,
            "group_add": self.group_add,
            "ulimits": self.ulimits,
            "pids_limit": self.pids_limit is not None,
        }
        return frozenset(name for name, value in declared.items() if value)

    def keeps(self, capability: str) -> bool:
        """Whether the sandbox's root still holds `capability` once the declared changes apply."""
        return capability in self.cap_add or not ({"ALL", capability} & self.cap_drop)


NO_SECURITY = SecurityOptions()


@dataclass(frozen=True, kw_only=True)
class Sandbox:
    """What a sandbox is made of: the image, its share of the machine, and what is mounted into it or attached
    to it. A planned `Unit` and the `InstanceSpec` the core asks the platform for share these fields."""

    image: str  # repo@sha256:... once planned
    resources: Resources
    hostname: str | None = None
    tty: bool = False
    stdin_open: bool = False
    memswap_limit: int | None = None  # memory plus swap in bytes; -1 is unlimited
    dns: tuple[str, ...] = ()
    dns_search: tuple[str, ...] = ()
    dns_opt: tuple[str, ...] = ()
    sysctls: Mapping[str, str] = field(default_factory=dict)  # namespaced keys only
    requirements: EnvironmentRequirements = field(default_factory=EnvironmentRequirements)
    mounts: tuple[SharedVolume, ...] = ()
    privileged: bool = False
    readonly_rootfs: bool = False
    tmpfs_mounts: tuple[TmpfsMount, ...] = ()
    shm_size_bytes: int | None = None  # None keeps the platform's default `/dev/shm`
    devices: frozenset[TaskDevice] = frozenset()
    security: SecurityOptions = NO_SECURITY

    def __post_init__(self) -> None:
        if not self.devices <= set(TASK_DEVICE_PATHS.values()):
            raise ValueError(f"unknown devices: {sorted(self.devices - set(TASK_DEVICE_PATHS.values()))}")


@dataclass(frozen=True)
class MainProcess:
    """The service's main process, started by `Lifecycle.start`: what Docker runs as the container's process.

    `env` is the complete process environment; a backend whose query API echoes creation parameters must not put it
    there. `stop` sends `stop_signal` and kills after `stop_grace_s`.
    """

    argv: tuple[str, ...]
    uid: int
    gid: int
    cwd: str
    env: Mapping[str, str]
    stop_signal: str = "SIGTERM"
    stop_grace_s: float = 10.0
    restart: str = "no"


MainStatus = Literal["created", "running", "exited", "gone"]


@dataclass(frozen=True)
class MainState:
    """The main process as `Lifecycle.state` reports it: not started yet, running, exited with `exit_code`, or gone
    (its record is lost, so how it ended is unknown). `reason` is the platform's explanation when it gives one."""

    status: MainStatus
    exit_code: int | None = None
    reason: str | None = None


@dataclass(frozen=True, kw_only=True)
class InstanceSpec(Sandbox):
    """Parameters for creating one instance. Contains only flotilla concepts.

    `main` is the service's main process, started later by `Lifecycle.start`; None is a service with no command,
    which keeps running until it is deleted. `entrypoint` is only for an instance the core runs no service in (a
    storage sandbox): its own resident process. `mounts` carry keys relative to the shared root.
    """

    labels: Mapping[str, str]
    timeout_seconds: int  # must be finite
    external: ExternalPolicy
    #: Placement group: the deployment places instances with equal values where they can link to each other.
    #: flotilla only expresses "same group", not where; deployments that don't need it ignore it. A trial gives
    #: units that must link the same value, one per trial.
    group: str | None = None
    main: MainProcess | None = None
    entrypoint: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProcessSpec:
    """Process spec for one execution (foreground or background).

    The process environment is **exactly** `env`, without platform component env mixed in (the backend fills
    in what is needed; see the backend docs). `stdin`, `stdout` and `stderr` name absolute paths in the instance
    that the process's standard streams are redirected from and to, opened as the process's own identity the way
    a shell's `<`, `>` and `2>` open them: a missing `stdin` ends the process before it runs, and an output file
    is created or truncated. None keeps the stream the backend's.
    """

    argv: tuple[str, ...]
    uid: int
    gid: int
    cwd: str
    env: Mapping[str, str]  # complete process environment
    timeout_s: float | None  # required for exec; None for background processes
    stdin: str | None = None
    stdout: str | None = None
    stderr: str | None = None


@dataclass(frozen=True)
class LinkNetwork:
    """One Compose network of a group: its members, and each name it resolves to the members it names
    (service name, aliases, `hostname`, `container_name`)."""

    members: frozenset[str]
    names: Mapping[str, frozenset[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class Topology:
    """What `connect` makes true for a group: its networks by name, and each member's Compose `extra_hosts`
    (host -> literal address). Member names are the keys of `connect`'s members."""

    networks: Mapping[str, LinkNetwork] = field(default_factory=dict)
    extra_hosts: Mapping[str, Mapping[str, str]] = field(default_factory=dict)

    def members(self) -> frozenset[str]:
        """Members on at least one network."""
        return frozenset().union(*(net.members for net in self.networks.values()))

    def linked(self) -> bool:
        """Whether any two members share a network, i.e. there is a link to make."""
        return any(len(net.members) > 1 for net in self.networks.values())


# Instance handles and state


@dataclass(frozen=True)
class InstanceHandle:
    """Instance handle returned by create.

    Contract: a handle can always be rebuilt from `iid` alone -- it carries nothing that cannot be derived from
    `iid`. On the create reconciliation path the core may only get `iid` from `list(labels)` (response lost,
    instance created), and must then build a handle from `iid` for `connect` / `exec`. Backends
    needing details such as the execd address keep an internal `iid -> details` map (OpenSandbox resolves the
    execd address via iid anyway) rather than stuffing them into the handle.
    """

    iid: str


@dataclass(frozen=True)
class InstanceState:
    """Instance state returned by `get` / `list`. `reason` / `message` are for diagnostics and error messages only."""

    iid: str
    status: InstanceStatus  # normalized semantic status; native platform state goes in reason
    expires_at: datetime | None
    labels: Mapping[str, str]
    reason: str | None = None
    message: str | None = None
    filesystem: FilesystemState | None = None
    #: The container security options the platform echoes back; `None` when it reports none or they are malformed.
    security: SecurityOptions | None = None
    #: The address the platform reports for the instance, when it reports one (`None` until it does).
    internal_address: str | None = None


@dataclass
class ExecAttempt:
    """Owned by one foreground call; never shared across retries or environments."""

    sent: bool = False
    command_id: str | None = None


@dataclass(frozen=True)
class ExecResult:
    """Result of a foreground execution.

    Past `ProcessSpec.timeout_s` the backend kills the process and returns `timed_out=True` (`exit_code` is
    whatever the backend got and must not be relied on). A timeout is a result of the command, not an exec
    channel failure: health checks count it as one failure, not as an infrastructure error.
    """

    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False


@dataclass(frozen=True)
class ProcessStatus:
    """Status query result for a background process.

    `found=False` means it could not be found (e.g. the exec daemon lost its records after a restart); the core
    treats it as `lost`. `error` is the exec daemon's reason for an exited process (start failure, signal, or
    exit status); None while it runs.
    """

    found: bool
    running: bool
    exit_code: int | None
    error: str | None = None
