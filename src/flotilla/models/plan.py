"""Validated runtime plans, dependencies, and mount ownership."""

from __future__ import annotations

import posixpath
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from flotilla.models.filesystem import RESERVED_MOUNTS, TmpfsMount, overlaps, validate_mounts
from flotilla.models.platform import Resources, SharedVolume, TaskDevice

Condition = Literal["service_started", "service_healthy", "service_completed_successfully"]
RestartPolicy = Literal["no", "always", "unless-stopped", "on-failure"]


@dataclass(frozen=True)
class ExecContext:
    """Exec context of a service: the main process, healthchecks, and client `execute` build `ProcessSpec` from it."""

    env: Mapping[str, str]  # image ENV -> env_file -> environment, with runtime parameters substituted
    uid: int
    gid: int
    cwd: str


@dataclass(frozen=True)
class Healthcheck:
    """Docker-style healthcheck. `test` is normalized to argv: `CMD` as is, `CMD-SHELL` as `["/bin/sh","-c",...]`."""

    test: tuple[str, ...]
    interval_s: float = 30.0
    timeout_s: float = 30.0
    retries: int = 3
    start_period_s: float = 0.0
    start_interval_s: float = 5.0

    def __post_init__(self) -> None:
        if not self.test:
            raise ValueError("healthcheck.test must not be empty (leave healthcheck unset for NONE / disable)")
        if self.interval_s <= 0 or self.timeout_s <= 0 or self.retries < 1 or self.start_interval_s <= 0:
            raise ValueError("healthcheck intervals and timeout must be > 0 and retries must be >= 1")
        if self.start_period_s < 0:
            raise ValueError("start_period_s must not be negative")


@dataclass(frozen=True)
class Mount:
    """A shared-storage mount of a unit: `key` is relative to this trial's directory
    (`launches/<launch>/<trial>/...`) and set up by prepare. A unit with one reference to a
    bind source gets an in-sandbox `Upload` instead of a mount. share is mounted into every
    unit by the orchestration core, not here.
    """

    key: str
    target: str
    read_only: bool


@dataclass(frozen=True)
class Upload:
    """A file or directory the client writes into the sandbox itself before the unit starts.

    `source` is what to copy, relative to the task directory on the client: a file lands at
    `target` itself, a directory is extracted into it, and `None` means an empty directory. One
    reference to a bind source -- read-only or this unit's own writable copy -- needs no shared
    storage, so nothing is mounted for it.
    """

    source: Path | None
    target: str


@dataclass(frozen=True)
class Unit:
    """One sandbox: a Compose service (or one replica)."""

    image: str
    resources: Resources
    context: ExecContext
    command: (
        tuple[str, ...] | None
    )  # main process argv; None means no main process (a standalone sandbox driven only by client exec)
    healthcheck: Healthcheck | None = None
    restart: RestartPolicy = "no"
    mounts: tuple[Mount, ...] = ()
    uploads: tuple[Upload, ...] = ()
    privileged: bool = False
    readonly_rootfs: bool = False
    tmpfs_mounts: tuple[TmpfsMount, ...] = ()
    shm_size_bytes: int | None = None
    devices: frozenset[TaskDevice] = frozenset()
    udp_ports: tuple[int, ...] = ()  # declared UDP ports: peer UDP traffic the task expects to work
    extra_hosts: Mapping[str, str] = field(default_factory=dict)  # name -> literal address

    @property
    def privileged_runtime(self) -> bool:
        """Devices are only offered on the privileged runtime."""
        return self.privileged or bool(self.devices)


@dataclass(frozen=True)
class Network:
    """A Compose network. `names`: name -> services, used to generate each unit's hosts."""

    internal: bool
    members: frozenset[str]
    names: Mapping[str, frozenset[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class Dependency:
    condition: Condition
    required: bool = True


@dataclass(frozen=True)
class TrialVolume:
    """A shared volume directory of this trial (references that share live storage).

    prepare creates it at `launches/<launch>/<trial>/<key>`: with `copy_from`, the client packs the
    source directory (relative to the task directory) and the anchor extracts it there; otherwise it
    creates an empty directory and chowns it to `owner`.
    """

    key: str
    owner: tuple[int, int] | None = None
    copy_from: str | None = None  # source directory relative to the task directory


@dataclass(frozen=True)
class TrialPlan:
    """All inputs of a trial. Unit names are Compose service names (replicas get their own) and `link` member names."""

    task: str  # task slug, written to the `flotilla/task` label (truncated)
    task_dir: Path  # the task's directory on the client, where uploads and volume sources are read
    units: Mapping[str, Unit]
    #: The unit the agent works in, and the default target of anything addressed to "the task".
    #: Unset means the only unit there is; a trial with several units has to name one. Read it
    #: through `agent`, which resolves the single-unit case.
    agent_service: str | None = None
    networks: Mapping[str, Network] = field(default_factory=dict)
    depends_on: Mapping[str, Mapping[str, Dependency]] = field(default_factory=dict)
    volumes: tuple[TrialVolume, ...] = ()
    external_units: frozenset[str] = frozenset()  # units granted external access by caller policy
    # Caller-owned storage: never prepared, seeded, chowned, or deleted by the trial.
    external_mounts: Mapping[str, tuple[SharedVolume, ...]] = field(default_factory=dict)
    # Workspace lifetime spans multiple environments; only its owner may delete it.
    workspace_root: str | None = None
    workspace_mounts: Mapping[str, tuple[SharedVolume, ...]] = field(default_factory=dict)

    @property
    def agent(self) -> str:
        """The unit anything addressed to "the task" goes to."""
        if self.agent_service is not None:
            return self.agent_service
        (only,) = self.units
        return only

    def validate(self) -> None:
        """Check cross-field consistency; raise `ValueError` if not (a manifest or translation bug, not platform)."""
        units = set(self.units)
        if not units:
            raise ValueError("a trial needs at least one unit")
        if self.agent_service is not None and self.agent_service not in units:
            raise ValueError(f"agent_service {self.agent_service!r} is not one of this trial's units")
        if self.agent_service is None and len(units) > 1:
            raise ValueError("a trial with several units must name its agent_service")
        for name, net in self.networks.items():
            _require_subset(net.members, units, f"members of network {name}")
            for host, targets in net.names.items():
                _require_subset(targets, net.members, f"services named {host} in network {name}")
        _require_subset(self.external_units, units, "external_units")
        _require_subset(set(self.external_mounts), units, "external_mounts")
        _require_subset(set(self.workspace_mounts), units, "workspace_mounts")
        if self.workspace_root is not None:
            _require_key(self.workspace_root, "workspace_root")
        if self.workspace_mounts and self.workspace_root is None:
            raise ValueError("workspace mounts require a workspace root")
        _require_subset(set(self.depends_on), units, "depends_on units")
        for dependent, deps in self.depends_on.items():
            # required: false deps may be absent (e.g. profile not selected) and do not block; required ones must exist.
            _require_subset({d for d, dep in deps.items() if dep.required}, units, f"dependencies of {dependent}")
            if dependent in deps:
                raise ValueError(f"{dependent} depends on itself")
            for dep, d in deps.items():
                if dep not in self.units:
                    continue
                # Compose has preconditions on dependencies for these conditions; `docker compose up` fails otherwise.
                if d.condition == "service_healthy" and self.units[dep].healthcheck is None:
                    raise ValueError(f"{dependent} depends on {dep} with service_healthy, but {dep} has no healthcheck")
                if d.condition == "service_completed_successfully" and self.units[dep].command is None:
                    raise ValueError(f"{dependent} waits for {dep} to complete, but {dep} has no main process")
        _require_acyclic(self.depends_on)
        keys = [v.key for v in self.volumes]
        for key in keys:
            _require_key(key, "trial volume key")
            if key == "_runtime" or key.startswith("_runtime/"):
                raise ValueError("trial volume key _runtime is reserved for framework scratch space")
        for volume in self.volumes:
            if volume.copy_from is not None and (
                not volume.copy_from or volume.copy_from.startswith("/") or ".." in volume.copy_from.split("/")
            ):
                raise ValueError(f"volume source must be a path inside the task directory: {volume.copy_from!r}")
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate trial volume key")
        for name, unit in self.units.items():
            mounted = [(m.target, m.read_only) for m in unit.mounts]
            mounted += [(m.mount_path, False) for m in unit.tmpfs_mounts]
            occupied = [other for other, _ in mounted]
            for upload in unit.uploads:
                if upload.source is not None:
                    _require_relative(upload.source, f"upload source of {name}")
                path = upload.target
                if (
                    not path.startswith("/")
                    or path.startswith("//")
                    or posixpath.normpath(path) != path
                    or any(ord(c) < 32 for c in path)
                ):
                    raise ValueError(f"{name}: upload target must be a canonical absolute path")
                if any(overlaps(path, reserved) for reserved in RESERVED_MOUNTS):
                    raise ValueError(f"{name}: upload target {path} conflicts with a reserved mount")
                for other, read_only in mounted:
                    if not overlaps(path, other):
                        continue
                    nested = path != other and path.startswith(other.rstrip("/") + "/")
                    if nested and not read_only:
                        # A Docker bind over a writable volume: the upload lands in the live
                        # mount, which is up by then, so the nested target is not a conflict.
                        continue
                    raise ValueError(f"{name}: upload target {path} conflicts with the mount at {other}")
                occupied.append(path)
            if unit.shm_size_bytes is not None:
                occupied.append("/dev/shm")
            for mount in self.workspace_mounts.get(name, ()):
                if self.workspace_root is None or not mount.key.startswith(self.workspace_root + "/"):
                    raise ValueError("workspace mount escapes the owned workspace")
            for mount in (*self.external_mounts.get(name, ()), *self.workspace_mounts.get(name, ())):
                _require_key(mount.key, f"external mount of {name}")
                if "_runtime" in mount.key.split("/"):
                    raise ValueError("external mount key _runtime is reserved for framework scratch space")
                if any(ord(c) < 32 for c in mount.key):
                    raise ValueError("external mount key contains control characters")
                path = mount.mount_path
                if (
                    not path.startswith("/")
                    or path.startswith("//")
                    or posixpath.normpath(path) != path
                    or any(ord(c) < 32 for c in path)
                ):
                    raise ValueError("external mount_path must be a canonical absolute directory")
                if mount in self.external_mounts.get(name, ()) and mount.read_only is not True:
                    raise ValueError("external mounts must be read-only")
                if any(overlaps(path, other) for other in (*RESERVED_MOUNTS, *occupied)):
                    raise ValueError(f"{name}: external mount {path} conflicts with another or reserved mount")
                occupied.append(path)
            validate_mounts(unit.tmpfs_mounts, (m.target for m in unit.mounts), shm_size_bytes=unit.shm_size_bytes)
            if unit.readonly_rootfs and unit.privileged_runtime:
                raise ValueError(f"{name}: readonly_rootfs cannot be combined with privileged")
            for m in unit.mounts:
                if any(overlaps(m.target, reserved) for reserved in RESERVED_MOUNTS):
                    raise ValueError(f"{name}: mount {m.target} conflicts with a reserved mount")
                _require_key(m.key, f"mount {m.target} of {name}")
                if m.key == "_runtime" or m.key.startswith("_runtime/"):
                    raise ValueError("mount key _runtime is reserved for framework scratch space")
                if not any(m.key == k or m.key.startswith(k + "/") for k in keys):
                    raise ValueError(f"{name} mounts undeclared trial volume {m.key}")
            if unit.restart != "no" and unit.command is None:
                raise ValueError(f"{name} has no main process but declares a restart policy")
            if unit.healthcheck is not None and unit.command is None:
                raise ValueError(f"{name} has no main process but declares a healthcheck")


def _require_relative(path: Path, what: str) -> None:
    parts = path.parts
    if not parts or any(p in ("", ".", "..", "/") for p in parts) or path.is_absolute():
        raise ValueError(f"{what} must be a relative path inside the task directory: {str(path)!r}")


def _require_key(key: str, what: str) -> None:
    """Path relative to the shared root: no empty, `.`, or `..` segments, no leading `/`. The empty string (the root
    itself) is always rejected."""
    if not key:
        raise ValueError(f"{what} is empty: cannot mount or operate on the shared root itself")
    if any(p in ("", ".", "..") for p in key.split("/")):
        raise ValueError(f"{what} is not a valid relative path: {key!r}")


def _require_acyclic(depends_on: Mapping[str, Mapping[str, Dependency]]) -> None:
    state: dict[str, int] = {}  # 1 = visiting, 2 = done

    def visit(node: str, path: list[str]) -> None:
        if state.get(node) == 2:
            return
        if state.get(node) == 1:
            cycle = [*path[path.index(node) :], node]
            raise ValueError(f"depends_on has a dependency cycle: {' -> '.join(cycle)}")
        state[node] = 1
        for dep in sorted(depends_on.get(node, {})):
            visit(dep, [*path, node])
        state[node] = 2

    for node in sorted(depends_on):
        visit(node, [])


def _require_subset(items: frozenset[str] | set[str], universe: set[str] | frozenset[str], what: str) -> None:
    unknown = set(items) - set(universe)
    if unknown:
        raise ValueError(f"{what} reference unknown units or services: {sorted(unknown)}")
