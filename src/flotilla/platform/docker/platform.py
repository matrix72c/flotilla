"""The Docker backend: one container per instance on a local Docker daemon.

A container's own process is Docker's init and Flotilla's placeholder: BusyBox, copied in with the archive API
before the container starts, keeping the container up until its expiry. The container therefore takes commands
from `create` on, and `start` runs the service's main process as a tracked background command (`Commands`), so
`state`, `logs` and `stop` are that command's. The placeholder is also the TTL Docker lacks: it exits once
`/.flotilla/expires` (epoch seconds, rewritten by `renew`) has passed, and the container, created with
`AutoRemove`, goes with it.

Files go in and out through the archive API, owner and mode in the tar headers, with no command and no
capability of the container's; what needs a command (`stat`, `list`, `remove`, fetching a tree) runs as root
through BusyBox with every capability (`InstanceRoot` with a privileged exec). The archive API works on the
container's own filesystem and its bind mounts, not on a tmpfs or a read-only root, so neither is offered.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import posixpath
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx

from flotilla._io import owned_io
from flotilla.backends import DEFAULT_PACING, Pacing
from flotilla.models.filesystem import memory_bytes
from flotilla.platform.base import (
    TASK_DEVICE_PATHS,
    Capabilities,
    Clock,
    ErrorCategory,
    ExecAttempt,
    ExecOutcomeUnknown,
    ExecResult,
    ExternalPolicy,
    FileRoot,
    FlotillaError,
    InstanceHandle,
    InstanceSpec,
    InstanceState,
    InstanceStatus,
    MainProcess,
    MainState,
    ProcessSpec,
    ProcessStatus,
    SharedVolume,
    Topology,
)
from flotilla.platform.docker.api import DockerApi, Entry, container_path, link_target, pack, single_member
from flotilla.platform.docker.commands import Commands, within
from flotilla.platform.docker.network import Networks
from flotilla.platform.pacing import Gated
from flotilla.platform.toolkit import BUSYBOX, InstanceRoot, busybox_binary

EXPIRES = "/.flotilla/expires"
#: The container's own process: wait for the expiry in `EXPIRES`, re-read every 30 s so `renew` takes effect, then
#: exit, which ends the container. A missing or unreadable expiry ends it too.
PLACEHOLDER = (
    f"b={BUSYBOX}; "
    f'while read end <{EXPIRES}; do now=$($b date +%s); [ "$now" -lt "$end" ] || exit 0; '
    "left=$((end - now)); $b sleep $((left < 30 ? left : 30)); done"
)
#: How many links `read_file` follows.
MAX_LINKS = 40
#: Tar headers on top of a file's own bytes.
ARCHIVE_SLACK = 1024 * 1024
_STATUS = {
    "running": InstanceStatus.RUNNING,
    "restarting": InstanceStatus.PENDING,
    "paused": InstanceStatus.UNKNOWN,
    "removing": InstanceStatus.TERMINAL,
    "exited": InstanceStatus.TERMINAL,
    "dead": InstanceStatus.TERMINAL,
}


@dataclass(frozen=True)
class _Record:
    """What this process created an instance with."""

    main: MainProcess | None
    mounts: tuple[SharedVolume, ...]
    labels: Mapping[str, str]


class DockerPlatform:
    """Satisfies `flotilla.platform.base.Platform` over one Docker daemon."""

    def __init__(
        self,
        api: DockerApi,
        *,
        caps: Capabilities,
        clock: Clock,
        roots: Mapping[str, str],
        pacing: Pacing = DEFAULT_PACING,
        output_limit: int = 8 * 1024 * 1024,
        confirm_timeout_s: float = 15.0,
    ) -> None:
        """`roots` maps each storage root (`"work"`, each `[inputs.<name>]`) to its directory on the Docker host."""
        self.caps = caps
        self._api = api
        self._clock = clock
        self._roots = dict(roots)
        self._create_gate = Gated(clock, pacing.create.rate, pacing.create.concurrency)
        self._create_timeout_s = pacing.create.request_timeout_s
        self._delete_gate = Gated(clock, None, pacing.reap.concurrency)
        self._confirm_timeout_s = confirm_timeout_s
        self._commands = Commands(
            api,
            clock,
            Gated(clock, pacing.exec.rate, pacing.exec.concurrency),
            output_limit=output_limit,
            confirm_timeout_s=confirm_timeout_s,
        )
        self._networks = Networks(api, self._commands)
        self._records: dict[str, _Record] = {}
        self._starting: set[str] = set()  # created, being set up by `create`
        self._expiry: dict[str, datetime] = {}
        self._mains: dict[str, str] = {}  # iid -> command ID of the started main process
        self._granted: set[tuple[str, str]] = set()  # volumes made writable for their writers, by (root, key)
        self._grant_locks: dict[tuple[str, str], asyncio.Lock] = {}

    # Lifecycle

    async def create(self, spec: InstanceSpec) -> InstanceHandle:
        body = self._body(spec)
        expires = self._clock.now().timestamp() + spec.timeout_seconds
        await self._create_gate.acquire()
        try:
            try:
                created = await within(
                    self._clock,
                    self._create_timeout_s,
                    self._api.json("POST", "/containers/create", "create container", json_body=body, ok=(201,)),
                )
            except TimeoutError:
                raise FlotillaError(
                    "docker create container: no answer in time", category=ErrorCategory.TRANSIENT, retryable=True
                ) from None
            except FlotillaError as exc:
                if exc.category is ErrorCategory.NOT_FOUND:  # the only thing create looks up is the image
                    raise FlotillaError(str(exc), category=ErrorCategory.IMAGE, retryable=False) from None
                raise
            iid = created.get("Id") if isinstance(created, dict) else None
            if not isinstance(iid, str) or not iid:
                raise FlotillaError(
                    "docker create container: answer has no ID", category=ErrorCategory.TRANSIENT, retryable=True
                )
            self._starting.add(iid)
            try:
                await self._set_up(iid, spec, expires)
            except FlotillaError:
                with contextlib.suppress(FlotillaError):  # else left to the core's sweep by labels
                    await self._remove(iid)
                raise
            finally:
                self._starting.discard(iid)
        finally:
            self._create_gate.release()
        self._records[iid] = _Record(spec.main, spec.mounts, dict(spec.labels))
        self._networks.remember(iid, spec.external)
        self._expiry[iid] = datetime.fromtimestamp(expires, tz=UTC)
        return InstanceHandle(iid)

    async def _set_up(self, iid: str, spec: InstanceSpec, expires: float) -> None:
        """BusyBox and the expiry in, off the default bridge (the egress is `connect`'s), then started."""
        binary = await owned_io(busybox_binary)
        await self._api.put_archive(
            iid,
            "/",
            pack(
                [
                    Entry(".flotilla", 0o755, 0, 0),
                    Entry(".flotilla/bin", 0o755, 0, 0),
                    Entry(".flotilla/bin/busybox", 0o755, 0, 0, binary),
                    Entry(".flotilla/run", 0o1777, 0, 0),
                    Entry(".flotilla/expires", 0o644, 0, 0, f"{int(expires)}\n".encode()),
                ]
            ),
        )
        await self._api.request(
            "POST",
            "/networks/bridge/disconnect",
            "leave the default bridge",
            json_body={"Container": iid, "Force": True},
            ok=(200,),
        )
        await self._api.request("POST", f"{container_path(iid)}/start", "start container", ok=(204, 304))
        if spec.entrypoint:
            # An instance that runs no service (a storage sandbox) still gets its own resident process.
            created = await self._api.json(
                "POST",
                f"{container_path(iid)}/exec",
                "create exec",
                json_body={"Cmd": list(spec.entrypoint), "AttachStdout": False, "AttachStderr": False},
                ok=(201,),
            )
            await self._api.request(
                "POST", f"/exec/{created['Id']}/start", "start exec", json_body={"Detach": True}, ok=(200,)
            )

    def _body(self, spec: InstanceSpec) -> dict[str, Any]:
        """The create request. No workload environment: the main process gets its own when it starts."""
        security = spec.security
        options = (["no-new-privileges:true"] if security.no_new_privileges else []) + (
            ["seccomp=unconfined"] if security.seccomp_unconfined else []
        )
        paths = {device: path for path, device in TASK_DEVICE_PATHS.items()}
        host: dict[str, Any] = {
            "Init": True,
            "AutoRemove": True,
            "NetworkMode": "bridge",  # left before start: a container cannot join networks from mode `none`
            "NanoCpus": int(Decimal(spec.resources.cpu) * 1_000_000_000),
            "Memory": memory_bytes(spec.resources.memory),
            "Binds": [self._bind(volume) for volume in spec.mounts],
            "Privileged": spec.privileged,
            "Devices": [
                {"PathOnHost": paths[d], "PathInContainer": paths[d], "CgroupPermissions": "rwm"}
                for d in sorted(spec.devices)
            ],
            "CapAdd": sorted(security.cap_add),
            "CapDrop": sorted(security.cap_drop),
            "SecurityOpt": options,
            "GroupAdd": [str(gid) for gid in security.group_add],
            "Ulimits": [
                {"Name": name, "Soft": value, "Hard": value} for name, value in sorted(security.ulimits.items())
            ],
        }
        optional = {
            "PidsLimit": security.pids_limit,
            "MemorySwap": spec.memswap_limit,
            "ShmSize": spec.shm_size_bytes,
            "Sysctls": dict(spec.sysctls) or None,
            "Dns": list(spec.dns) or None,
            "DnsSearch": list(spec.dns_search) or None,
            "DnsOptions": list(spec.dns_opt) or None,
        }
        host.update({key: value for key, value in optional.items() if value is not None})
        body: dict[str, Any] = {
            "Image": spec.image,
            "Entrypoint": [BUSYBOX, "sh", "-c", PLACEHOLDER],
            "Cmd": ["flotilla"],
            "User": "0:0",
            "WorkingDir": "/",
            "Labels": dict(spec.labels),
            "HostConfig": host,
        }
        if spec.hostname:
            body["Hostname"] = spec.hostname
        return body

    def _bind(self, volume: SharedVolume) -> str:
        root = self._roots.get(volume.root)
        if root is None:
            raise FlotillaError(
                f"volume uses unconfigured storage root {volume.root!r}",
                category=ErrorCategory.INVALID,
                retryable=False,
            )
        source = posixpath.join(root, volume.key) if volume.key else root
        if ":" in source or ":" in volume.mount_path:
            raise FlotillaError("docker bind paths cannot contain ':'", category=ErrorCategory.INVALID, retryable=False)
        return f"{source}:{volume.mount_path}:{'ro' if volume.read_only else 'rw'}"

    def forget_creates(self, labels: Mapping[str, str]) -> None:
        """Nothing to forget: a create that lost its answer is found by its labels, never by local records."""

    async def get(self, iid: str) -> InstanceState:
        info = await self._api.json("GET", f"{container_path(iid)}/json", "inspect container")
        state = info.get("State") or {}
        return self._state(iid, str(state.get("Status") or ""), (info.get("Config") or {}).get("Labels") or {}, state)

    async def list(self, labels: Mapping[str, str]) -> list[InstanceState]:
        filters = json.dumps({"label": [f"{key}={value}" for key, value in sorted(labels.items())]})
        listed = await self._api.json(
            "GET", "/containers/json", "list containers", params={"all": "1", "filters": filters}
        )
        return [self._state(str(item["Id"]), str(item.get("State") or ""), item.get("Labels") or {}) for item in listed]

    def _state(
        self, iid: str, native: str, labels: Mapping[str, str], detail: Mapping[str, Any] | None = None
    ) -> InstanceState:
        if native == "created":
            status = InstanceStatus.PENDING if iid in self._starting else InstanceStatus.TERMINAL
        else:
            status = _STATUS.get(native, InstanceStatus.UNKNOWN)
        reason = native or None
        if detail and native in ("exited", "dead"):
            reason = f"{native} ({detail.get('ExitCode')})" + (", OOM killed" if detail.get("OOMKilled") else "")
        if native == "created" and status is InstanceStatus.TERMINAL:
            reason = "created, never started"
        return InstanceState(
            iid=iid,
            status=status,
            expires_at=self._expiry.get(iid),
            labels={str(k): str(v) for k, v in labels.items()},
            reason=reason,
        )

    async def start(self, handle: InstanceHandle) -> None:
        record = self._record(handle.iid)
        for volume in record.mounts:
            if volume.writers:
                await self._grant(handle.iid, volume)
        main = record.main
        if main is None:
            return
        proc = ProcessSpec(argv=main.argv, uid=main.uid, gid=main.gid, cwd=main.cwd, env=main.env, timeout_s=None)
        self._mains[handle.iid] = await self._commands.spawn(handle.iid, proc)

    async def _grant(self, iid: str, volume: SharedVolume) -> None:
        """Make a volume writable by every identity that writes it, once per volume: owned by its one writer, or by
        the first of several with everything in it opened to every identity. Content seeded into it was written
        as its one writer, or as root."""
        key = (volume.root, volume.key)
        async with self._grant_locks.setdefault(key, asyncio.Lock()):
            if key in self._granted:
                return
            uid, gid = min(volume.writers)
            commands: list[tuple[str, ...]] = [(BUSYBOX, "chown", f"{uid}:{gid}", "--", volume.mount_path)]
            if len(volume.writers) > 1:
                commands.append((BUSYBOX, "chmod", "-R", "a+rwX", "--", volume.mount_path))
            for argv in commands:
                result = await self._root(iid, argv)
                if result.exit_code != 0 or result.timed_out:
                    raise FlotillaError(
                        f"cannot make {volume.mount_path} writable: {argv[1]} exited {result.exit_code}",
                        category=ErrorCategory.TRANSIENT,
                        retryable=True,
                    )
            self._granted.add(key)

    async def state(self, handle: InstanceHandle) -> MainState:
        if self._record(handle.iid).main is None:
            return MainState("running")
        command = self._mains.get(handle.iid)
        if command is None:
            return MainState("created")
        status = await self._commands.status(command)
        if not status.found:
            return MainState("gone", reason="docker has no record of the main process")
        if status.running:
            return MainState("running")
        return MainState("exited", status.exit_code, status.error)

    async def logs(self, handle: InstanceHandle, *, nbytes: int) -> bytes:
        command = self._mains.get(handle.iid)
        return b"" if command is None else await self._commands.output(handle.iid, command, nbytes=nbytes)

    async def stop(self, handle: InstanceHandle) -> None:
        main = self._record(handle.iid).main
        command = self._mains.get(handle.iid)
        if main is None or command is None:
            return
        stopped = await self._commands.stop(
            handle.iid,
            command,
            signal=main.stop_signal,
            grace=main.stop_grace_s,
            timeout=self._confirm_timeout_s,
        )
        if not stopped:
            raise ExecOutcomeUnknown("main process could not be confirmed stopped", command_id=command)

    async def delete(self, iid: str) -> None:
        await self._delete_gate.acquire()
        try:
            try:
                info = await self._api.json("GET", f"{container_path(iid)}/json", "inspect container")
                networks = set(((info.get("NetworkSettings") or {}).get("Networks") or {}).keys())
            except FlotillaError as exc:
                if exc.category is not ErrorCategory.NOT_FOUND:
                    raise
                networks = set()
            await self._remove(iid)
        finally:
            self._delete_gate.release()
        networks |= self._networks.forget(iid)
        self._forget(iid)
        await self._networks.release(networks)

    async def _remove(self, iid: str) -> None:
        # 409: its removal is already in progress (its expiry ended it); `get` confirms when it is gone.
        await self._api.request(
            "DELETE",
            container_path(iid),
            "delete container",
            params={"force": "1", "v": "1"},
            ok=(200, 204, 404, 409),
        )

    def _forget(self, iid: str) -> None:
        self._records.pop(iid, None)
        self._expiry.pop(iid, None)
        self._mains.pop(iid, None)

    async def renew(self, iid: str, expires_at: datetime) -> None:
        data = f"{int(expires_at.timestamp())}\n".encode()
        await self._api.put_archive(iid, posixpath.dirname(EXPIRES), pack([Entry("expires", 0o644, 0, 0, data)]))
        self._expiry[iid] = expires_at

    async def aclose(self) -> None:
        try:
            await self._api.aclose()
        finally:
            self._records.clear()
            self._expiry.clear()
            self._mains.clear()

    def _record(self, iid: str) -> _Record:
        record = self._records.get(iid)
        if record is None:
            raise FlotillaError(
                f"instance {iid[:12]} was not created by this process; its main process is unknown",
                category=ErrorCategory.INVALID,
                retryable=False,
            )
        return record

    # Execution

    async def exec(
        self, handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None
    ) -> ExecResult:
        return await self._commands.exec(handle.iid, proc, attempt=attempt)

    async def spawn(self, handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None) -> str:
        return await self._commands.spawn(handle.iid, proc, attempt=attempt)

    async def status(self, handle: InstanceHandle, pid: str) -> ProcessStatus:
        return await self._commands.status(pid)

    async def output(self, handle: InstanceHandle, pid: str, *, nbytes: int) -> bytes:
        return await self._commands.output(handle.iid, pid, nbytes=nbytes)

    async def stop_process(self, handle: InstanceHandle, pid: str, *, timeout: float) -> None:
        if not await self._commands.stop(handle.iid, pid, timeout=timeout):
            raise ExecOutcomeUnknown(f"command could not be confirmed stopped within {timeout:.0f}s", command_id=pid)

    async def _root(self, iid: str, argv: tuple[str, ...], *, timeout_s: float = 300.0) -> ExecResult:
        proc = ProcessSpec(
            argv=argv, uid=0, gid=0, cwd="/", env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}, timeout_s=timeout_s
        )
        return await self._commands.exec(iid, proc, privileged=True)

    async def _root_command(self, handle: InstanceHandle, proc: ProcessSpec) -> ExecResult:
        """The file root's own commands: as root with every capability, whatever the container dropped."""
        return await self._commands.exec(handle.iid, proc, privileged=True)

    # Files

    def files(self, handle: InstanceHandle) -> FileRoot:
        return InstanceRoot(self, handle, clock=self._clock, limit=self.caps.max_transfer_bytes, run=self._root_command)

    async def make_dir(self, handle: InstanceHandle, path: str, *, mode: int, uid: int, gid: int) -> None:
        """Only the missing directories go into the archive: an entry for an existing one would reset its owner
        and mode."""
        path = _absolute(path)
        missing: list[str] = []
        current = path
        while current != "/":
            found = await self._api.path_stat(handle.iid, current)
            if found is not None:
                if not (found.is_dir or found.is_link):
                    raise FlotillaError(
                        f"{current} exists and is not a directory", category=ErrorCategory.INVALID, retryable=False
                    )
                break
            missing.append(posixpath.basename(current))
            current = posixpath.dirname(current)
        else:
            if await self._api.path_stat(handle.iid, "/") is None:
                raise FlotillaError(
                    f"docker container {handle.iid[:12]} not found", category=ErrorCategory.NOT_FOUND, retryable=False
                )
        if not missing:
            return
        names = ["/".join(reversed(missing[i:])) for i in range(len(missing) - 1, -1, -1)]
        await self._api.put_archive(handle.iid, current, pack([Entry(name, mode, uid, gid) for name in names]))

    async def write_file(
        self, handle: InstanceHandle, path: str, data: bytes, *, mode: int, uid: int, gid: int
    ) -> None:
        path = _absolute(path)
        entry = Entry(posixpath.basename(path), mode, uid, gid, data)
        await self._api.put_archive(handle.iid, posixpath.dirname(path), pack([entry]))

    async def read_file(self, handle: InstanceHandle, path: str) -> bytes:
        path = _absolute(path)
        limit = None if self.caps.max_transfer_bytes is None else self.caps.max_transfer_bytes + ARCHIVE_SLACK
        for _ in range(MAX_LINKS):
            member = single_member(await self._api.get_archive(handle.iid, path, limit=limit), path)
            if member.data is not None:
                return member.data
            assert member.link is not None
            path = link_target(path, member.link)
        raise FlotillaError(f"{path}: too many links", category=ErrorCategory.INVALID, retryable=False)

    # Network

    async def connect(self, members: Mapping[str, InstanceHandle], topology: Topology) -> None:
        labels = {name: self._records[h.iid].labels for name, h in members.items() if h.iid in self._records}
        await self._networks.connect(members, topology, labels)

    async def set_egress(self, handle: InstanceHandle, policy: ExternalPolicy) -> None:
        await self._networks.set_egress(handle.iid, policy)


def _absolute(path: str) -> str:
    normalized = posixpath.normpath(path)
    if not posixpath.isabs(path) or normalized.startswith("//"):
        raise FlotillaError(f"path must be absolute: {path!r}", category=ErrorCategory.INVALID, retryable=False)
    return normalized


def build(
    *,
    socket: str,
    caps: Capabilities,
    clock: Clock,
    roots: Mapping[str, str],
    pacing: Pacing = DEFAULT_PACING,
    output_limit: int = 8 * 1024 * 1024,
    confirm_timeout_s: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> DockerPlatform:
    """A platform on the daemon at `socket`; `transport` is for tests. Call `aclose()` when done."""
    return DockerPlatform(
        DockerApi(socket, transport=transport),
        caps=caps,
        clock=clock,
        roots=roots,
        pacing=pacing,
        output_limit=output_limit,
        confirm_timeout_s=confirm_timeout_s,
    )
