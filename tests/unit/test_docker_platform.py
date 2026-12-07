"""The Docker backend without a daemon: configuration, request mapping, error classes, lost creates, confirmed
stops and the archive file interface, against `httpx.MockTransport`. `tests/docker` runs it against a daemon."""

from __future__ import annotations

import asyncio
import io
import json
import re
import struct
import tarfile
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from flotilla.config import PlatformConfig
from flotilla.platform.base import (
    ErrorCategory,
    ExecAttempt,
    ExecOutcomeUnknown,
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    InstanceSpec,
    InstanceStatus,
    LinkNetwork,
    MainProcess,
    MainState,
    ProcessSpec,
    Resources,
    SecurityOptions,
    SharedVolume,
    Topology,
)
from flotilla.platform.docker import DockerPlatform, LocalImages, build
from flotilla.platform.docker.images import LocalImageError
from flotilla.platform.docker.network import NETWORK_LABEL
from flotilla.platform.toolkit import BUSYBOX
from flotilla.testing.platform import ManualClock

Route = Callable[[httpx.Request], httpx.Response]


def docker_config(**table: Any) -> PlatformConfig:
    return PlatformConfig.from_mapping(
        {"backend": "docker", "backends": {"docker": table}, "storage": {"host_path": "/srv/shared"}}
    )


def frames(stdout: bytes = b"", stderr: bytes = b"") -> bytes:
    out = b""
    for stream, data in ((1, stdout), (2, stderr)):
        if data:
            out += struct.pack(">BxxxL", stream, len(data)) + data
    return out


def tar_of(name: str, data: bytes | None = None, link: str | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        info = tarfile.TarInfo(name)
        if link is not None:
            info.type, info.linkname = tarfile.SYMTYPE, link
            archive.addfile(info)
        else:
            info.size = len(data or b"")
            archive.addfile(info, io.BytesIO(data or b""))
    return buf.getvalue()


def stat_header(mode: int) -> dict[str, str]:
    import base64

    return {"X-Docker-Container-Path-Stat": base64.b64encode(json.dumps({"name": "x", "mode": mode}).encode()).decode()}


class Forever(httpx.AsyncByteStream):
    """An exec output stream that never ends: the command outlives its deadline."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        await asyncio.Event().wait()
        yield b""


class FakeDocker:
    """Answers by (method, path regex), first match wins; records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: list[tuple[str, re.Pattern[str], Route]] = []
        self.exec_bodies: list[dict[str, Any]] = []
        self.on("POST", r"/containers/create", lambda r: httpx.Response(201, json={"Id": "c1"}))
        self.on("PUT", r"/containers/\w+/archive", lambda r: httpx.Response(200))
        self.on("POST", r"/networks/bridge/disconnect", lambda r: httpx.Response(200))
        self.on("POST", r"/containers/\w+/start", lambda r: httpx.Response(204))
        self.on("POST", r"/containers/\w+/exec", self._exec)
        self.on("POST", r"/exec/\w+/start", lambda r: httpx.Response(200, content=frames(b"ok\n")))
        self.on(
            "GET", r"/exec/\w+/json", lambda r: httpx.Response(200, json={"Running": False, "ExitCode": 0, "Pid": 7})
        )
        self.on("DELETE", r"/containers/\w+", lambda r: httpx.Response(204))
        self.on("GET", r"/containers/\w+/json", lambda r: httpx.Response(404, json={"message": "No such container"}))

    def on(self, method: str, path: str, route: Route) -> None:
        self.routes.insert(0, (method, re.compile(f"/v1.44{path}"), route))

    def _exec(self, request: httpx.Request) -> httpx.Response:
        self.exec_bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"Id": f"e{len(self.exec_bodies)}"})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for method, path, route in self.routes:
            if request.method == method and path.fullmatch(request.url.path):
                return route(request)
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    def calls(self) -> list[str]:
        return [f"{r.method} {r.url.path.removeprefix('/v1.44')}" for r in self.requests]


def platform_on(fake: FakeDocker, clock: Any = None) -> DockerPlatform:
    cfg = docker_config()
    return build(
        socket="/run/docker.sock",
        caps=cfg.platform_capabilities(),
        clock=clock or ManualClock(),
        roots={"work": "/srv/shared", "layers": "/srv/layers"},
        confirm_timeout_s=2.0,
        transport=httpx.MockTransport(fake),
    )


def spec(**fields: Any) -> InstanceSpec:
    values: dict[str, Any] = {
        "image": "sha256:" + "a" * 64,
        "resources": Resources(cpu="1.5", memory="512Mi"),
        "labels": {"flotilla/launch": "L", "flotilla/unit": "main"},
        "timeout_seconds": 600,
        "external": ExternalPolicy(mode="none"),
    }
    return InstanceSpec(**(values | fields))


PROC = ProcessSpec(argv=("echo", "hi"), uid=1000, gid=1000, cwd="/app", env={"K": "v", "a.b": "c"}, timeout_s=5.0)


# Configuration


def test_the_docker_table_needs_no_credential_and_has_no_endpoint() -> None:
    cfg = docker_config()
    assert cfg.credential({}) == ""
    cfg.bind_credentials("/nonexistent")  # nothing to bind: the file is not even read
    for key, value in (("credential_env", "TOKEN"), ("endpoint", "http://x"), ("token", "SECRET")):
        with pytest.raises(ValidationError) as error:
            docker_config(**{key: value})
        assert f"backends.docker.{key}" in str(error.value) and "SECRET" not in str(error.value)
    with pytest.raises(ValidationError, match="absolute path"):
        docker_config(socket="docker.sock")


def test_docker_binds_host_directories_only() -> None:
    with pytest.raises(ValidationError, match=r"storage\.volumes must be host"):
        PlatformConfig.from_mapping(
            {"backend": "docker", "backends": {"docker": {}}, "storage": {"volumes": "pvc", "claim_name": "c"}}
        )
    with pytest.raises(ValidationError, match="host_path must be an absolute path"):
        PlatformConfig.from_mapping({"backend": "docker", "backends": {"docker": {}}, "storage": {"host_path": "rel"}})


def test_capabilities_offer_what_create_maps_and_nothing_it_cannot() -> None:
    caps = docker_config().platform_capabilities()
    assert caps.external_forms == {"none", "any"}
    assert (caps.readonly_rootfs, caps.native_tmpfs, caps.tty, caps.stdin_open, caps.restart) == (False,) * 5
    assert caps.link and caps.link_udp and caps.shared_volume and caps.privileged and caps.stop_signal
    assert caps.file_owner_needs == {"CHOWN", "DAC_OVERRIDE", "FOWNER"}


def test_opensandbox_still_requires_its_endpoint_and_credential() -> None:
    from flotilla.testing.config import config_data

    data = config_data()
    del data["opensandbox"]["credential_env"]
    with pytest.raises(ValidationError, match=r"opensandbox\.credential_env"):
        PlatformConfig.from_mapping(data)


# Lifecycle


@pytest.mark.asyncio
async def test_create_maps_the_spec_and_starts_the_placeholder_before_returning() -> None:
    fake = FakeDocker()
    platform = platform_on(fake)
    request = spec(
        hostname="web",
        mounts=(
            SharedVolume("launches/L/t/data", "/data", False, writers=frozenset({(1000, 1000)})),
            SharedVolume("rt", "/opt/rt", True, root="layers"),
        ),
        privileged=True,
        devices=frozenset({"fuse"}),
        security=SecurityOptions(cap_drop=frozenset({"ALL"}), no_new_privileges=True, pids_limit=100, group_add=(5,)),
        shm_size_bytes=1 << 26,
        sysctls={"net.ipv4.ip_forward": "1"},
        dns=("1.1.1.1",),
        memswap_limit=1 << 30,
    )
    handle = await platform.create(request)
    assert handle == InstanceHandle("c1")
    assert fake.calls() == [
        "POST /containers/create",
        "PUT /containers/c1/archive",
        "POST /networks/bridge/disconnect",
        "POST /containers/c1/start",
    ]
    body = json.loads(fake.requests[0].content)
    host = body["HostConfig"]
    assert body["Image"] == request.image and body["Labels"] == request.labels and body["Hostname"] == "web"
    assert body["Entrypoint"][:3] == [BUSYBOX, "sh", "-c"] and "Env" not in body
    assert (host["Init"], host["AutoRemove"], host["NanoCpus"], host["Memory"]) == (
        True,
        True,
        1_500_000_000,
        512 << 20,
    )
    assert host["Binds"] == ["/srv/shared/launches/L/t/data:/data:rw", "/srv/layers/rt:/opt/rt:ro"]
    assert host["Devices"] == [{"PathOnHost": "/dev/fuse", "PathInContainer": "/dev/fuse", "CgroupPermissions": "rwm"}]
    assert (host["CapDrop"], host["SecurityOpt"], host["PidsLimit"], host["GroupAdd"]) == (
        ["ALL"],
        ["no-new-privileges:true"],
        100,
        ["5"],
    )
    assert (host["ShmSize"], host["Sysctls"], host["Dns"], host["MemorySwap"]) == (
        1 << 26,
        {"net.ipv4.ip_forward": "1"},
        ["1.1.1.1"],
        1 << 30,
    )
    put = fake.requests[1]
    assert put.url.params["path"] == "/" and put.url.params["noOverwriteDirNonDir"] == "1"
    with tarfile.open(fileobj=io.BytesIO(put.content)) as archive:
        members = {m.name: m for m in archive.getmembers()}
    assert members[".flotilla/bin/busybox"].mode == 0o755 and members[".flotilla/run"].mode == 0o1777
    assert int(archive_file(put.content, ".flotilla/expires")) == int(ManualClock().now().timestamp()) + 600


def archive_file(data: bytes, name: str) -> bytes:
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        stream = archive.extractfile(name)
        assert stream is not None
        return stream.read()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "category"),
    [
        (httpx.Response(404, json={"message": "No such image: x"}), ErrorCategory.IMAGE),
        (httpx.Response(500, json={"message": "boom"}), ErrorCategory.TRANSIENT),
        (httpx.Response(400, json={"message": "bad"}), ErrorCategory.INVALID),
    ],
)
async def test_create_errors_are_classified(answer: httpx.Response, category: ErrorCategory) -> None:
    fake = FakeDocker()
    fake.on("POST", "/containers/create", lambda r: answer)
    with pytest.raises(FlotillaError) as error:
        await platform_on(fake).create(spec())
    assert error.value.category is category and error.value.stage is None


@pytest.mark.asyncio
async def test_a_create_without_an_answer_is_transient_and_found_again_by_its_labels() -> None:
    fake = FakeDocker()

    def lost(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("lost", request=request)

    fake.on("POST", "/containers/create", lost)
    listing: list[dict[str, Any]] = [{"Id": "c9", "State": "created", "Labels": {"flotilla/launch": "L"}}]
    fake.on("GET", "/containers/json", lambda r: httpx.Response(200, json=listing))
    platform = platform_on(fake)
    with pytest.raises(FlotillaError) as error:
        await platform.create(spec())
    assert error.value.category is ErrorCategory.TRANSIENT and error.value.retryable
    (found,) = await platform.list({"flotilla/launch": "L"})
    assert json.loads(fake.requests[-1].url.params["filters"]) == {"label": ["flotilla/launch=L"]}
    assert fake.requests[-1].url.params["all"] == "1"
    # Never started by the create that lost its answer, so it never will be: the core recreates it.
    assert (found.iid, found.status) == ("c9", InstanceStatus.TERMINAL)


@pytest.mark.asyncio
async def test_a_create_that_fails_after_the_container_exists_removes_it() -> None:
    fake = FakeDocker()
    fake.on("POST", r"/containers/\w+/start", lambda r: httpx.Response(500, json={"message": "no"}))
    with pytest.raises(FlotillaError, match="start container"):
        await platform_on(fake).create(spec())
    assert fake.calls()[-1] == "DELETE /containers/c1"


@pytest.mark.asyncio
async def test_get_normalizes_docker_states() -> None:
    fake = FakeDocker()
    states = iter(["running", "exited", "paused"])
    fake.on(
        "GET",
        r"/containers/\w+/json",
        lambda r: httpx.Response(
            200, json={"State": {"Status": next(states), "ExitCode": 3}, "Config": {"Labels": {"a": "b"}}}
        ),
    )
    platform = platform_on(fake)
    assert [(await platform.get("c1")).status for _ in range(3)] == [
        InstanceStatus.RUNNING,
        InstanceStatus.TERMINAL,
        InstanceStatus.UNKNOWN,
    ]


@pytest.mark.asyncio
async def test_delete_accepts_gone_and_raises_on_rejection() -> None:
    fake = FakeDocker()
    platform = platform_on(fake)
    fake.on("DELETE", r"/containers/\w+", lambda r: httpx.Response(404, json={"message": "gone"}))
    await platform.delete("c1")
    fake.on("DELETE", r"/containers/\w+", lambda r: httpx.Response(409, json={"message": "removal in progress"}))
    await platform.delete("c1")
    fake.on("DELETE", r"/containers/\w+", lambda r: httpx.Response(500, json={"message": "busy"}))
    with pytest.raises(FlotillaError) as error:
        await platform.delete("c1")
    assert error.value.category is ErrorCategory.TRANSIENT


@pytest.mark.asyncio
async def test_renew_rewrites_the_expiry_the_placeholder_reads() -> None:
    fake = FakeDocker()
    platform = platform_on(fake)
    expires = ManualClock().now()
    await platform.renew("c1", expires)
    put = fake.requests[-1]
    assert put.url.params["path"] == "/.flotilla"
    assert int(archive_file(put.content, "expires")) == int(expires.timestamp())


# Execution


@pytest.mark.asyncio
async def test_exec_runs_exactly_the_argv_identity_cwd_and_env() -> None:
    fake = FakeDocker()
    fake.on("POST", r"/exec/\w+/start", lambda r: httpx.Response(200, content=frames(b"out", b"err")))
    fake.on("GET", r"/exec/\w+/json", lambda r: httpx.Response(200, json={"Running": False, "ExitCode": 3, "Pid": 9}))
    attempt = ExecAttempt()
    result = await platform_on(fake).exec(InstanceHandle("c1"), PROC, attempt=attempt)
    assert (result.exit_code, result.stdout, result.stderr, result.timed_out) == (3, b"out", b"err", False)
    (body,) = fake.exec_bodies
    assert (body["User"], body["WorkingDir"]) == ("1000:1000", "/app") and "Privileged" not in body
    assert sorted(body["Env"]) == ["FLOTILLA_ENV_0=c", "K=v"]
    assert body["Cmd"][:3] == [BUSYBOX, "sh", "-c"] and body["Cmd"][-2:] == ["echo", "hi"]
    assert "env -i" in " ".join(body["Cmd"]) and "v" not in body["Cmd"]
    assert attempt.sent and attempt.command_id is not None and attempt.command_id.startswith("e1.")


def _pid_route(pid: bytes) -> Route:
    return lambda r: httpx.Response(200, content=tar_of("pid", pid))


@pytest.mark.asyncio
async def test_a_timed_out_command_is_stopped_with_its_session_and_confirmed() -> None:
    fake = FakeDocker()
    clock = ManualClock()
    running = {"value": True}
    started: list[str] = []

    def start(request: httpx.Request) -> httpx.Response:
        started.append(request.url.path)
        if len(started) == 1:
            return httpx.Response(200, stream=Forever())
        argv = fake.exec_bodies[-1]["Cmd"]
        if argv[1] == "pkill":
            running["value"] = False
            return httpx.Response(200, content=b"")
        return httpx.Response(200, content=b"")  # pgrep finds nothing

    def inspect(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/e1/json"):
            return httpx.Response(
                200, json={"Running": running["value"], "ExitCode": None if running["value"] else 137}
            )
        argv = fake.exec_bodies[int(request.url.path.split("/")[-2][1:]) - 1]["Cmd"]
        return httpx.Response(200, json={"Running": False, "ExitCode": 1 if argv[1] == "pgrep" else 0})

    fake.on("POST", r"/exec/\w+/start", start)
    fake.on("GET", r"/exec/\w+/json", inspect)
    fake.on("GET", r"/containers/\w+/archive", _pid_route(b"42\n"))
    result = await clock.run(platform_on(fake, clock).exec(InstanceHandle("c1"), PROC))
    assert result.timed_out
    kills = [b["Cmd"] for b in fake.exec_bodies if b["Cmd"][1] == "pkill"]
    assert kills == [[BUSYBOX, "pkill", "-KILL", "-s", "42"]]
    # Signalled and confirmed as the command's own identity, which needs no capability; nothing is privileged.
    assert all(b["User"] == "1000:1000" and "Privileged" not in b for b in fake.exec_bodies)


@pytest.mark.asyncio
async def test_a_stop_that_cannot_be_confirmed_leaves_the_outcome_unknown() -> None:
    fake = FakeDocker()
    clock = ManualClock()
    fake.on(
        "POST",
        r"/exec/\w+/start",
        lambda r: httpx.Response(200, stream=Forever()) if r.url.path.endswith("/e1/start") else httpx.Response(200),
    )
    fake.on("GET", r"/exec/\w+/json", lambda r: httpx.Response(200, json={"Running": True, "ExitCode": None}))
    fake.on("GET", r"/containers/\w+/archive", _pid_route(b"42\n"))
    with pytest.raises(ExecOutcomeUnknown):
        await clock.run(platform_on(fake, clock).exec(InstanceHandle("c1"), PROC))


@pytest.mark.asyncio
async def test_a_lost_output_stream_after_sending_is_an_unknown_outcome() -> None:
    fake = FakeDocker()

    def dropped(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("dropped", request=request)

    fake.on("POST", r"/exec/\w+/start", dropped)
    attempt = ExecAttempt()
    with pytest.raises(ExecOutcomeUnknown):
        await platform_on(fake).exec(InstanceHandle("c1"), PROC, attempt=attempt)
    assert attempt.sent


@pytest.mark.asyncio
async def test_a_refused_exec_create_was_not_sent() -> None:
    fake = FakeDocker()
    fake.on("POST", r"/containers/\w+/exec", lambda r: httpx.Response(409, json={"message": "K=v is not running"}))
    attempt = ExecAttempt()
    with pytest.raises(FlotillaError) as error:
        await platform_on(fake).exec(InstanceHandle("c1"), PROC, attempt=attempt)
    assert not attempt.sent and error.value.category is ErrorCategory.INVALID
    assert "K=v" not in str(error.value)  # the daemon's message about an exec may quote its environment


@pytest.mark.asyncio
async def test_background_commands_report_status_output_and_lost_records() -> None:
    fake = FakeDocker()
    platform = platform_on(fake)
    handle = InstanceHandle("c1")
    pid = await platform.spawn(handle, ProcessSpec(("sleep", "9"), 0, 0, "/", {}, None))
    body = fake.exec_bodies[0]
    assert (body["AttachStdout"], json.loads(fake.requests[-1].content)) == (False, {"Detach": True, "Tty": False})
    assert ".out 2>&1" in " ".join(body["Cmd"])
    fake.on("GET", r"/exec/\w+/json", lambda r: httpx.Response(200, json={"Running": True, "ExitCode": None}))
    assert (await platform.status(handle, pid)).running
    fake.on("GET", r"/exec/\w+/json", lambda r: httpx.Response(404, json={"message": "No such exec instance"}))
    assert not (await platform.status(handle, pid)).found
    fake.on("GET", r"/exec/\w+/json", lambda r: httpx.Response(200, json={"Running": False, "ExitCode": 0}))
    fake.on("POST", r"/exec/\w+/start", lambda r: httpx.Response(200, content=frames(b"tail")))
    assert await platform.output(handle, pid, nbytes=10) == b"tail"
    assert fake.exec_bodies[-1]["Cmd"][:4] == [BUSYBOX, "tail", "-c", "10"]


@pytest.mark.asyncio
async def test_the_main_process_starts_after_its_volumes_are_granted_and_stops_with_its_signal() -> None:
    fake = FakeDocker()
    clock = ManualClock()
    platform = platform_on(fake, clock)
    main = MainProcess(("serve",), 1000, 1000, "/", {}, stop_signal="SIGINT", stop_grace_s=1.0)
    volume = SharedVolume("launches/L/t/v", "/data", False, writers=frozenset({(1000, 1000), (2000, 2000)}))
    handle = await clock.run(platform.create(spec(main=main, mounts=(volume,))))
    assert (await platform.state(handle)).status == "created"
    await clock.run(platform.start(handle))
    grants = [b for b in fake.exec_bodies if {"chown", "chmod"} & set(b["Cmd"])]
    assert all(b["User"] == "0:0" and "Privileged" not in b for b in grants)
    assert [b["Cmd"][-5:] for b in grants] == [
        [BUSYBOX, "chown", "1000:1000", "--", "/data"],
        ["chmod", "-R", "a+rwX", "--", "/data"],
    ]
    assert fake.exec_bodies[-1]["User"] == "1000:1000" and fake.exec_bodies[-1]["Cmd"][-1] == "serve"
    alive = {"main": True}

    def inspect(request: httpx.Request) -> httpx.Response:
        index = int(request.url.path.split("/")[-2][1:]) - 1
        cmd = fake.exec_bodies[index]["Cmd"]
        if cmd[-1] == "serve":
            return httpx.Response(200, json={"Running": alive["main"], "ExitCode": None if alive["main"] else 130})
        if cmd[1] == "pkill":
            alive["main"] = False
        return httpx.Response(200, json={"Running": False, "ExitCode": 1 if cmd[1] == "pgrep" else 0})

    fake.on("GET", r"/exec/\w+/json", inspect)
    fake.on("GET", r"/containers/\w+/archive", _pid_route(b"77"))
    await clock.run(platform.stop(handle))
    assert [b["Cmd"][1:3] for b in fake.exec_bodies if b["Cmd"][1] == "pkill"] == [["pkill", "-INT"]]
    assert await platform.state(handle) == MainState("exited", 130)


# Files


@pytest.mark.asyncio
async def test_make_dir_archives_only_the_missing_directories() -> None:
    fake = FakeDocker()
    existing = {"/a": 1 << 31 | 0o755}

    def head(request: httpx.Request) -> httpx.Response:
        path = request.url.params["path"]
        if path in existing:
            return httpx.Response(200, headers=stat_header(existing[path]))
        return httpx.Response(404)

    fake.on("HEAD", r"/containers/\w+/archive", head)
    await platform_on(fake).make_dir(InstanceHandle("c1"), "/a/b/c", mode=0o700, uid=5, gid=6)
    put = fake.requests[-1]
    assert put.method == "PUT" and put.url.params["path"] == "/a"
    with tarfile.open(fileobj=io.BytesIO(put.content)) as archive:
        assert [(m.name, m.mode, m.uid, m.gid, m.isdir()) for m in archive.getmembers()] == [
            ("b", 0o700, 5, 6, True),
            ("b/c", 0o700, 5, 6, True),
        ]
    existing["/a/b/c"] = 1 << 31 | 0o755
    count = len(fake.requests)
    await platform_on(fake).make_dir(InstanceHandle("c1"), "/a/b/c", mode=0o700, uid=5, gid=6)
    assert [r.method for r in fake.requests[count:]] == ["HEAD"]  # exists: owner and mode stay


@pytest.mark.asyncio
async def test_write_file_and_read_file_go_through_the_archive_api() -> None:
    fake = FakeDocker()
    platform = platform_on(fake)
    await platform.write_file(InstanceHandle("c1"), "/etc/app.conf", b"x=1", mode=0o4750, uid=7, gid=8)
    put = fake.requests[-1]
    assert put.url.params["path"] == "/etc"
    with tarfile.open(fileobj=io.BytesIO(put.content)) as archive:
        (member,) = archive.getmembers()
    assert (member.name, member.mode, member.uid, member.gid, member.size) == ("app.conf", 0o4750, 7, 8, 3)

    archives = {"/etc/link": tar_of("link", link="real"), "/etc/real": tar_of("real", b"content")}
    fake.on("GET", r"/containers/\w+/archive", lambda r: httpx.Response(200, content=archives[r.url.params["path"]]))
    assert await platform.read_file(InstanceHandle("c1"), "/etc/link") == b"content"
    fake.on("GET", r"/containers/\w+/archive", lambda r: httpx.Response(404, json={"message": "no such file"}))
    with pytest.raises(FlotillaError) as error:
        await platform.read_file(InstanceHandle("c1"), "/missing")
    assert error.value.category is ErrorCategory.NOT_FOUND


@pytest.mark.asyncio
async def test_the_file_root_runs_its_commands_as_root_with_the_containers_own_capabilities() -> None:
    fake = FakeDocker()
    fake.on("POST", r"/exec/\w+/start", lambda r: httpx.Response(200, content=frames(b"644 7 8 3 regular file\n")))
    stat = await platform_on(fake).files(InstanceHandle("c1")).stat("etc/app.conf")
    assert stat is not None and (stat.mode, stat.uid, stat.gid, stat.kind) == (0o644, 7, 8, "file")
    (body,) = fake.exec_bodies
    assert body["User"] == "0:0" and "Privileged" not in body


# Network


@pytest.mark.asyncio
async def test_connect_makes_internal_networks_with_aliases_and_an_egress_network_without_icc() -> None:
    fake = FakeDocker()
    fake.on("POST", r"/networks/prune", lambda r: httpx.Response(200, json={}))
    fake.on("POST", r"/networks/create", lambda r: httpx.Response(201, json={"Id": "n"}))
    joined: list[tuple[str, dict[str, Any]]] = []
    missing = {"egress"}

    def join(request: httpx.Request) -> httpx.Response:
        name = request.url.path.split("/")[-2]
        if name.endswith("egress") and missing:
            missing.clear()
            return httpx.Response(404, json={"message": "network not found"})
        joined.append((name, json.loads(request.content)))
        return httpx.Response(200)

    fake.on("POST", r"/networks/[\w-]+/connect", join)
    fake.on("POST", r"/networks/[\w-]+/disconnect", lambda r: httpx.Response(200))
    fake.on("POST", r"/containers/create", lambda r: httpx.Response(201, json={"Id": f"c{len(fake.requests)}"}))
    clock = ManualClock()
    platform = platform_on(fake, clock)
    web = await clock.run(platform.create(spec(external=ExternalPolicy(mode="any"))))
    db = await clock.run(platform.create(spec(external=ExternalPolicy(mode="none"))))
    topology = Topology(
        networks={
            "default": LinkNetwork(frozenset({"web", "db"}), {"db": frozenset({"db"}), "cache": frozenset({"db"})})
        }
    )
    await platform.connect({"web": web, "db": db}, topology)
    creates = [json.loads(r.content) for r in fake.requests if r.url.path.endswith("/networks/create")]
    link, egress = creates
    assert link["Internal"] and link["Options"] == {"com.docker.network.bridge.inhibit_ipv4": "true"}
    assert link["Labels"] == {"flotilla/launch": "L", "flotilla/unit": "main", NETWORK_LABEL: "link:default"}
    assert not egress["Internal"] and egress["Options"] == {"com.docker.network.bridge.enable_icc": "false"}
    aliases = {body["Container"]: body["EndpointConfig"]["Aliases"] for _, body in joined if _.endswith("-0")}
    assert aliases == {web.iid: [], db.iid: ["cache", "db"]}
    assert [body["Container"] for name, body in joined if name.endswith("egress")] == [web.iid]
    await platform.set_egress(web, ExternalPolicy(mode="none"))
    assert fake.calls()[-1].endswith("egress/disconnect")
    with pytest.raises(FlotillaError) as error:
        await platform.set_egress(web, ExternalPolicy.allowlist(["example.com"]))
    assert error.value.category is ErrorCategory.INVALID


# Image configs


def test_image_configs_come_from_the_local_daemon_pinned_to_the_image_id() -> None:
    answers = {
        "/v1.44/images/python:3.12/json": httpx.Response(
            200, json={"Id": "sha256:" + "b" * 64, "Config": {"Cmd": ["python3"], "User": ""}}
        )
    }

    def route(request: httpx.Request) -> httpx.Response:
        return answers.get(request.url.path, httpx.Response(404, json={"message": "No such image"}))

    images = LocalImages("/run/docker.sock", transport=httpx.MockTransport(route))
    assert images.resolve("python:3.12") == ("sha256:" + "b" * 64, {"Cmd": ["python3"], "User": ""})
    with pytest.raises(LocalImageError, match="not in the local Docker daemon"):
        images.resolve("missing:1")
    images.close()


def test_planning_on_docker_refuses_an_allowlist(tmp_path: Path) -> None:
    from flotilla.flow.run import Refused, RunConfig
    from flotilla.flow.run import plan as plan_run
    from flotilla.testing.planning import FakeConfigs

    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "instruction.md").write_text("x\n")
    (task / "tests").mkdir()
    (task / "tests/test.sh").write_text("#!/bin/sh\n")
    (task / "task.toml").write_text(
        '[environment]\ndocker_image = "img@sha256:'
        + "c" * 64
        + '"\nnetwork_mode = "allowlist"\nallowed_hosts = ["a.example"]\n'
    )
    with pytest.raises(Refused) as refused:
        plan_run(docker_config(), FakeConfigs(), task, RunConfig(run_id="r", output_dir=tmp_path / "out"))
    assert refused.value.origin == "platform" and "egress 'allowlist'" in str(refused.value)


COMPOSE_DROPPING = """\
services:
  main:
    user: "1000:1000"
    cap_drop: [{caps}]
    volumes: ["./input:/input:ro"]
"""


@pytest.mark.parametrize(("dropped", "refused"), [("ALL", True), ("FOWNER", True), ("NET_RAW, SYS_CHROOT", False)])
def test_admission_refuses_uploads_whose_file_operations_lose_a_capability(
    tmp_path: Path, dropped: str, refused: bool
) -> None:
    from flotilla.flow.run import Refused, RunConfig
    from flotilla.flow.run import plan as plan_run
    from flotilla.testing.planning import FakeConfigs

    task = tmp_path / "task"
    (task / "environment/input").mkdir(parents=True)
    (task / "environment/input/data.txt").write_text("x")
    (task / "instruction.md").write_text("x\n")
    (task / "tests").mkdir()
    (task / "tests/test.sh").write_text("#!/bin/sh\n")
    (task / "task.toml").write_text('[environment]\ndocker_image = "img@sha256:' + "c" * 64 + '"\n')
    (task / "environment/docker-compose.yaml").write_text(COMPOSE_DROPPING.format(caps=dropped))
    config = RunConfig(run_id="r", output_dir=tmp_path / "out")
    if not refused:
        plan_run(docker_config(), FakeConfigs(), task, config)
        return
    with pytest.raises(Refused) as error:
        plan_run(docker_config(), FakeConfigs(), task, config)
    assert error.value.origin == "platform" and "require capabilities removed by cap_drop" in str(error.value)


def test_the_example_platform_file_loads() -> None:
    cfg = PlatformConfig.from_toml(Path(__file__).parents[2] / "deployments/examples/docker.toml")
    assert cfg.backend == "docker" and cfg.credential({}) == ""
