"""Explicit lifecycle filesystem dialect; upstream requests omit extension fields."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from flotilla.models.filesystem import memory_bytes
from flotilla.models.platform import SecurityOptions
from flotilla.platform.base import Capabilities, FilesystemLimits, FilesystemState, InstanceSpec, TmpfsMount
from flotilla.platform.toolkit import TRANSFER_LIMIT_BYTES

FilesystemProtocol = Literal["upstream", "sandbox-system-v1"]
#: Internal `/dev/shm` size extension (Kubernetes quantity, at most the requested memory). Managed per instance.
SHM_SIZE_EXTENSION = "sandbox-system.io/shm-size"
#: Internal container-security extensions: key -> `SecurityOptions` field they carry.
SECURITY_EXTENSIONS = {
    "cap_drop": "sandbox-system.io/cap-drop",
    "cap_add": "sandbox-system.io/cap-add",
    "no_new_privileges": "sandbox-system.io/no-new-privileges",
    "seccomp": "sandbox-system.io/seccomp-profile",
    "group_add": "sandbox-system.io/group-add",
    "ulimits": "sandbox-system.io/ulimits",
    "pids_limit": "sandbox-system.io/pids-limit",
}
INTERNAL_LIMITS = FilesystemLimits(
    max_tmpfs_mounts=8,
    forbidden_paths=(
        "/run",
        "/var/run",
        "/opt/opensandbox",
        "/dev",
        "/proc",
        "/sys",
        "/sandbox-data",
        "/data",
        "/var/lib/docker",
    ),
    memory_budget=True,
)


@dataclass(frozen=True)
class FilesystemSettings:
    protocol: FilesystemProtocol = "upstream"

    def capabilities(self, caps: Capabilities) -> Capabilities:
        caps = replace(caps, file_owner_needs=frozenset({"SETUID", "SETGID"}), max_transfer_bytes=TRANSFER_LIMIT_BYTES)
        if self.protocol == "sandbox-system-v1":
            return replace(caps, filesystem_limits=INTERNAL_LIMITS)
        if caps.readonly_rootfs or caps.native_tmpfs or caps.shm_size or caps.security:
            return replace(caps, readonly_rootfs=False, native_tmpfs=False, shm_size=False, security=frozenset())
        return caps

    def extensions(self, spec: InstanceSpec, security: SecurityOptions) -> dict[str, str]:
        if self.protocol == "upstream":
            return {}
        out = security_extensions(security)
        if spec.shm_size_bytes is not None:
            out[SHM_SIZE_EXTENSION] = str(spec.shm_size_bytes)
        return out

    def compile(self, spec: InstanceSpec) -> dict[str, Any]:
        if self.protocol == "upstream":
            return {}
        return {
            "readOnlyRootFilesystem": spec.readonly_rootfs,
            "tmpfsMounts": [
                {
                    "mountPath": m.mount_path,
                    "size": str(_resolved_size(m)),
                    "mode": f"{m.mode:04o}",
                    "uid": m.uid,
                    "gid": m.gid,
                }
                for m in spec.tmpfs_mounts
            ],
        }


UPSTREAM_FILESYSTEM = FilesystemSettings()


def security_extensions(options: SecurityOptions) -> dict[str, str]:
    """Only what the task declares: an absent key leaves the platform's baseline."""
    k = SECURITY_EXTENSIONS
    out: dict[str, str] = {}
    if options.cap_drop:
        out[k["cap_drop"]] = ",".join(sorted(options.cap_drop))
    if options.cap_add:
        out[k["cap_add"]] = ",".join(sorted(options.cap_add))
    if options.no_new_privileges:
        out[k["no_new_privileges"]] = "true"
    if options.seccomp_unconfined:
        out[k["seccomp"]] = "unconfined"
    if options.group_add:
        out[k["group_add"]] = ",".join(str(g) for g in options.group_add)
    if options.ulimits:
        out[k["ulimits"]] = ",".join(f"{name}={value}" for name, value in sorted(options.ulimits.items()))
    if options.pids_limit is not None:
        out[k["pids_limit"]] = str(options.pids_limit)
    return out


def parse_security(item: Mapping[str, Any]) -> SecurityOptions | None:
    """The declared options as the platform echoes them in `extensions`; None when an echoed value is malformed."""
    extensions = item.get("extensions") or {}
    if not isinstance(extensions, dict):
        return None
    k = SECURITY_EXTENSIONS

    def names(key: str) -> frozenset[str]:
        return frozenset(part.strip() for part in str(extensions.get(key, "")).split(",") if part.strip())

    try:
        ulimits = {}
        for part in names(k["ulimits"]):
            name, _, value = part.partition("=")
            ulimits[name] = int(value)
        pids = extensions.get(k["pids_limit"])
        return SecurityOptions(
            cap_drop=names(k["cap_drop"]),
            cap_add=names(k["cap_add"]),
            no_new_privileges=str(extensions.get(k["no_new_privileges"], "")).lower() == "true",
            seccomp_unconfined=extensions.get(k["seccomp"]) == "unconfined",
            group_add=tuple(sorted(int(g) for g in names(k["group_add"]))),
            ulimits=ulimits,
            pids_limit=None if pids is None else int(pids),
        )
    except ValueError:
        return None


def _resolved_size(mount: TmpfsMount) -> int:
    if mount.size_bytes is None:
        raise ValueError(f"tmpfs mount {mount.mount_path} reached the platform without a resolved size")
    return mount.size_bytes


def parse_effective(item: Mapping[str, Any]) -> FilesystemState | None:
    """Malformed/missing effective data must never pass verification; do not retain the response (it contains env)."""
    if type(item.get("readOnlyRootFilesystem")) is not bool:
        return None
    raw = item.get("tmpfsMounts", [])
    if not isinstance(raw, list):
        return None
    mounts = []
    try:
        for m in raw:
            if not isinstance(m, dict) or not isinstance(m.get("mode"), str):
                return None
            mode = m["mode"]
            if not 1 <= len(mode) <= 4 or any(c not in "01234567" for c in mode):
                return None
            mounts.append(TmpfsMount(m["mountPath"], memory_bytes(m["size"]), int(mode, 8), m["uid"], m["gid"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if len({m.mount_path for m in mounts}) != len(mounts):
        return None
    # The platform echoes an explicit shm size in `extensions` and omits the key for its default.
    extensions = item.get("extensions") or {}
    shm = extensions.get(SHM_SIZE_EXTENSION) if isinstance(extensions, dict) else None
    try:
        shm_bytes = None if shm is None else memory_bytes(shm)
    except (TypeError, ValueError):
        return None
    return FilesystemState(item["readOnlyRootFilesystem"], tuple(sorted(mounts, key=lambda m: m.mount_path)), shm_bytes)
