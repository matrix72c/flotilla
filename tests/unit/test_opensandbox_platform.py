"""OpenSandboxPlatform assembly: create request body, wholesale policy replacement in connect and set_egress, hosts,
and methods delegating
to the right routes.

See REFERENCE.md, the OpenSandbox backend section. A path-routed `httpx.MockTransport` handler covers the
control plane (`/v1/sandboxes...`) and the execd proxy prefix (`/v1/sandboxes/{id}/proxy/44772/...`). execd
NDJSON streams and file semantics are covered in `test_opensandbox_execd.py`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import ipaddress
import json
from collections.abc import Callable, Coroutine
from typing import Any, Literal

import httpx
import pytest

from flotilla.backends import CreatePacing, ExecPacing, Pacing, ReapPacing
from flotilla.core import labels
from flotilla.core.deletion import Deleter
from flotilla.core.reaper import Reaper
from flotilla.platform.base import (
    Capabilities,
    ErrorCategory,
    ExecResult,
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    InstanceSpec,
    InstanceStatus,
    LinkNetwork,
    MainProcess,
    MainState,
    Platform,
    ProcessSpec,
    Resources,
    SharedVolume,
    TmpfsMount,
    Topology,
)
from flotilla.platform.opensandbox import OpenSandboxPlatform, StorageSettings, build
from flotilla.platform.opensandbox.base import EXECD_TOKEN_HEADER, MANAGED_CREATE_FIELDS
from flotilla.platform.opensandbox.execd import BUSYBOX
from flotilla.platform.opensandbox.filesystem import SHM_SIZE_EXTENSION, UPSTREAM_FILESYSTEM, FilesystemSettings
from flotilla.platform.opensandbox.network import NetworkSettings
from flotilla.platform.toolkit import TRANSFER_LIMIT_BYTES
from flotilla.testing.platform import ManualClock

Handler = Callable[[httpx.Request], httpx.Response]
AsyncHandler = Callable[[httpx.Request], Coroutine[Any, Any, httpx.Response]]  # for requests that take virtual time

SETTINGS = NetworkSettings(sandbox_cidrs=("10.0.0.0/16",), platform_cidrs=("169.254.169.254/32",))
NONE = ExternalPolicy(mode="none")
HOST_STORAGE = StorageSettings(host_path="/mnt/shared")
PORTS = [{"containerPort": 44772, "name": "execd", "protocol": "tcp"}]


def _spec(unit: str, external: ExternalPolicy = NONE) -> InstanceSpec:
    return InstanceSpec(
        image="reg/app@sha256:abc",
        entrypoint=("/.flotilla/bin/busybox", "sleep", "2147483647"),
        labels={"flotilla/unit": unit},
        timeout_seconds=10800,
        resources=Resources(cpu="1", memory="2Gi"),
        mounts=(SharedVolume(key="launches/L/t/data", mount_path="/srv", read_only=False),),
        external=external,
    )


#: Nothing here waits: the manual clock only moves when a test drives it.
FAST_PACING = Pacing(
    create=CreatePacing(rate=10_000, concurrency=64),
    reap=ReapPacing(concurrency=16),
    exec=ExecPacing(rate=10_000, concurrency=64),
)


def _platform(
    handler: Handler | AsyncHandler,
    clock: ManualClock,
    *,
    caps: Capabilities,
    storage: StorageSettings = HOST_STORAGE,
    create_fields: dict[str, object] | None = None,
    extensions: dict[str, object] | None = None,
    privileged_extensions: dict[str, object] | None = None,
    group_extension: str | None = None,
    settings: NetworkSettings = SETTINGS,
    filesystem: FilesystemSettings = UPSTREAM_FILESYSTEM,
    volume_ownership: tuple[Literal["ordinary", "privileged"], ...] = (),
    pacing: Pacing = FAST_PACING,
) -> OpenSandboxPlatform:
    return build(
        endpoint="http://os.test",
        credential="ak:secret",
        clock=clock,
        settings=settings,
        storage=storage,
        caps=caps,
        extensions={"project": "p1"} if extensions is None else extensions,
        privileged_extensions=privileged_extensions,
        create_fields=create_fields,
        group_extension=group_extension,
        volume_ownership=volume_ownership,
        pacing=pacing,
        transport=httpx.MockTransport(handler),
        filesystem=filesystem,
    )


def test_satisfies_platform_protocol(clock: ManualClock, caps: Capabilities) -> None:
    platform = _platform(lambda r: httpx.Response(200, json={}), clock, caps=caps)
    assert isinstance(platform, Platform)
    assert platform.caps == dataclasses.replace(
        caps, file_owner_needs=frozenset({"SETUID", "SETGID"}), max_transfer_bytes=TRANSFER_LIMIT_BYTES
    )


async def _create_body(
    clock: ManualClock, caps: Capabilities, spec: InstanceSpec, **platform_kwargs: Any
) -> dict[str, Any]:
    """Assemble the backend from `platform_kwargs`, issue one create and return the request body."""
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "x"})

    await clock.run(_platform(handler, clock, caps=caps, **platform_kwargs).create(spec))
    (body,) = bodies
    return body


def _with_create(handler: Handler, *ids: str) -> Handler:
    """`POST /sandboxes` returns `ids` in order; other requests go to `handler`."""
    pending = iter(ids)

    def wrapped(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sandboxes" and request.method == "POST":
            return httpx.Response(200, json={"id": next(pending)})
        return handler(request)

    return wrapped


def _reaper_spec(unit: str) -> InstanceSpec:
    return dataclasses.replace(_spec(unit), labels={labels.LAUNCH: "L", labels.TRIAL: "t", labels.UNIT: unit})


# ───────────────────────────── create ─────────────────────────────


@pytest.mark.asyncio
async def test_creates_waiting_for_the_rate_limit_outlive_the_request_timeout(
    clock: ManualClock, caps: Capabilities
) -> None:
    # A burst of 21 creates at 2 a second against a 5 s request timeout: the ones still waiting for the rate limit
    # at 5 s are sent in their turn and answered. The timeout covers a request once sent, not the wait before it, and
    # the reaper adds no deadline of its own.
    pacing = Pacing(
        create=CreatePacing(rate=2.0, concurrency=64, request_timeout_s=5.0),
        reap=ReapPacing(concurrency=16),
        exec=ExecPacing(rate=10_000, concurrency=64),
    )
    sent: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sandboxes" and request.method == "POST", request
        sent.append(clock.monotonic())
        return httpx.Response(200, json={"id": f"sb-{len(sent)}"})

    platform = _platform(handler, clock, caps=caps, pacing=pacing)
    reaper = Reaper(platform, clock, "L", Deleter(platform, clock))
    reaper.track("t")
    handles = await clock.run(
        asyncio.gather(*(reaper.create("t", unit, _reaper_spec(unit)) for unit in (f"u{i}" for i in range(21))))
    )
    assert {handle.iid for handle in handles} == {f"sb-{i}" for i in range(1, 22)}
    assert sent == [i / 2 for i in range(21)]


@pytest.mark.asyncio
async def test_create_builds_request_body(clock: ManualClock, caps: Capabilities) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"id": "sb-1"})

    handle = await clock.run(_platform(handler, clock, caps=caps).create(_spec("db")))
    assert handle == InstanceHandle(iid="sb-1")
    (request,) = requests
    assert request.url.path == "/v1/sandboxes"
    assert request.headers.get("OPEN-SANDBOX-API-KEY") == "ak:secret"
    body: dict[str, Any] = json.loads(request.content)
    assert body["image"] == {"uri": "reg/app@sha256:abc"}
    assert body["entrypoint"] == ["/.flotilla/bin/busybox", "sleep", "2147483647"]
    assert body["metadata"]["flotilla/unit"] == "db"
    assert len(body["metadata"]["flotilla/create-id"]) == 16
    assert body["timeout"] == 10800
    # Both equal: upstream K8s gets Guaranteed QoS; deployments honoring only resourceRequests still get the
    # original value.
    assert body["resourceLimits"] == body["resourceRequests"] == {"cpu": "1", "memory": "2Gi"}
    assert body["volumes"] == [
        {
            "name": "v0",
            "host": {"path": "/mnt/shared"},
            "mountPath": "/srv",
            "readOnly": False,
            "subPath": "launches/L/t/data",
        }
    ]
    # Every instance carries a networkPolicy (otherwise no egress sidecar); none + no peers at create
    # = deny-all.
    assert body["networkPolicy"] == {"defaultAction": "deny", "egress": []}
    assert body["extensions"] == {"project": "p1"}
    # env holds only the execd access token (workload environment is passed per exec).
    assert list(body["env"]) == ["EXECD_ACCESS_TOKEN"] and len(body["env"]["EXECD_ACCESS_TOKEN"]) >= 32
    assert "ports" not in body  # only added via the deployment's create_fields


_Classes = tuple[Literal["ordinary", "privileged"], ...]
_OWNED_MOUNT = {"name": "v0", "host": {"path": "/mnt/shared"}, "mountPath": "/srv", "readOnly": False}
_DECLARED = {"subPath": "launches/L/t/data", "uid": 33, "gid": 33, "mode": "0755"}
_PLAIN = {"subPath": "launches/L/t/data"}


async def _create_handle(
    clock: ManualClock, caps: Capabilities, spec: InstanceSpec, **platform_kwargs: Any
) -> tuple[dict[str, Any], InstanceHandle]:
    """The first volume entry of one create and the handle it returned."""
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "x"})

    handle = await clock.run(_platform(handler, clock, caps=caps, **platform_kwargs).create(spec))
    (body,) = bodies
    return body["volumes"][0], handle


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("privileged", "classes", "declared"),
    [
        (False, ("ordinary",), True),
        (False, ("privileged",), False),
        (True, ("ordinary",), False),
        (True, ("privileged",), True),
        (True, ("ordinary", "privileged"), True),
        (False, (), False),
    ],
)
async def test_create_declares_volume_ownership_by_instance_class(
    clock: ManualClock, caps: Capabilities, privileged: bool, classes: _Classes, declared: bool
) -> None:
    """The deployment names the classes whose create declares; which runtime the platform then gives an instance
    is not something flotilla reads."""
    spec = dataclasses.replace(
        _spec("db"),
        privileged=privileged,
        mounts=(
            SharedVolume(key="launches/L/t/data", mount_path="/srv", read_only=False, writers=frozenset({(33, 33)})),
        ),
    )
    entry, _ = await _create_handle(clock, caps, spec, volume_ownership=classes)
    assert entry == _OWNED_MOUNT | (_DECLARED if declared else _PLAIN)


@pytest.mark.asyncio
@pytest.mark.parametrize("classes", [("ordinary",), ("privileged",), ("ordinary", "privileged")])
async def test_a_mount_without_writers_declares_nothing_even_where_ownership_is_declared(
    clock: ManualClock, caps: Capabilities, classes: _Classes
) -> None:
    # The storage sandbox mounts the work root itself: nothing may name an owner or a mode for it.
    spec = dataclasses.replace(
        _spec("gc"), mounts=(SharedVolume(key="", mount_path="/flotilla-root", read_only=False),)
    )
    entry, _ = await _create_handle(clock, caps, spec, volume_ownership=classes)
    assert entry == {"name": "v0", "host": {"path": "/mnt/shared"}, "mountPath": "/flotilla-root", "readOnly": False}


@pytest.mark.asyncio
async def test_create_merges_create_fields(clock: ManualClock, caps: Capabilities) -> None:
    body = await _create_body(clock, caps, _spec("db"), create_fields={"ports": PORTS})
    assert body["ports"] == PORTS
    assert body["networkPolicy"] == {"defaultAction": "deny", "egress": []}  # managed fields unaffected


@pytest.mark.asyncio
async def test_filesystem_wire_format_is_explicit_and_upstream_unchanged(
    clock: ManualClock, caps: Capabilities
) -> None:
    body = await _create_body(clock, caps, _spec("db"))
    assert "readOnlyRootFilesystem" not in body and "tmpfsMounts" not in body
    caps = dataclasses.replace(caps, readonly_rootfs=True, native_tmpfs=True)
    spec = dataclasses.replace(
        _spec("db"), readonly_rootfs=True, tmpfs_mounts=(TmpfsMount("/tmp", 16777216, 0o750, 1000, 1001),)
    )
    # Whether upstream may carry these at all is decided by capability composition, not here: the
    # upstream dialect simply has no fields for them (see test_filesystem.py).
    body = await _create_body(clock, caps, spec, filesystem=FilesystemSettings("sandbox-system-v1"))
    assert body["readOnlyRootFilesystem"] is True
    assert body["tmpfsMounts"] == [{"mountPath": "/tmp", "size": "16777216", "mode": "0750", "uid": 1000, "gid": 1001}]
    default = await _create_body(clock, caps, _spec("plain"), filesystem=FilesystemSettings("sandbox-system-v1"))
    assert default["readOnlyRootFilesystem"] is False and default["tmpfsMounts"] == []


@pytest.mark.asyncio
async def test_shm_size_is_a_per_instance_internal_extension(clock: ManualClock, caps: Capabilities) -> None:
    # Filesystem compatibility (missing evidence, memory budget) is decided at admission; here the compiled
    # request is what matters.
    internal = FilesystemSettings("sandbox-system-v1")
    spec = dataclasses.replace(_spec("db"), shm_size_bytes=1073741824)
    caps = dataclasses.replace(caps, shm_size=True)
    body = await _create_body(clock, caps, spec, filesystem=internal)
    assert body["extensions"] == {"project": "p1", SHM_SIZE_EXTENSION: "1073741824"}
    plain = await _create_body(clock, caps, _spec("plain"), filesystem=internal)
    assert plain["extensions"] == {"project": "p1"}
    with pytest.raises(ValueError, match="shm-size"):
        _platform(lambda r: httpx.Response(200), clock, caps=caps, extensions={SHM_SIZE_EXTENSION: "8Gi"})


@pytest.mark.asyncio
@pytest.mark.parametrize("effective", [None, False, True])
async def test_effective_rootfs_is_checked_after_id_adoption_and_can_be_deleted(
    clock: ManualClock,
    caps: Capabilities,
    effective: bool | None,
) -> None:
    seen: list[str] = []
    body: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        if request.method == "POST":
            body.update(json.loads(request.content))
            return httpx.Response(200, json={"id": "fs"})
        if request.method == "DELETE":
            return httpx.Response(204)
        response: dict[str, Any] = {"id": "fs", "status": {"state": "Running"}, "metadata": body["metadata"]}
        if effective is not None:
            response.update(readOnlyRootFilesystem=effective, tmpfsMounts=[])
        return httpx.Response(200, json=response)

    platform = _platform(
        handler,
        clock,
        caps=dataclasses.replace(caps, readonly_rootfs=True),
        filesystem=FilesystemSettings("sandbox-system-v1"),
    )
    handle = await clock.run(platform.create(dataclasses.replace(_spec("db"), readonly_rootfs=True)))
    assert handle.iid == "fs"  # caller can register cleanup before verification
    if effective is True:
        state = await clock.run(platform.get(handle.iid))
        assert state.filesystem and state.filesystem.readonly_rootfs
    else:
        with pytest.raises(FlotillaError, match="effective filesystem") as failure:
            await clock.run(platform.get(handle.iid))
        assert not failure.value.retryable
    await clock.run(platform.delete(handle.iid))
    assert seen == ["POST", "GET", "DELETE"]
    await platform.aclose()


@pytest.mark.asyncio
async def test_unsupported_filesystem_501_never_retries_or_removes_fields(
    clock: ManualClock, caps: Capabilities
) -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            501, json={"code": "NOT_SUPPORTED", "message": "runtime does not support readonly rootfs"}
        )

    platform = _platform(
        handler,
        clock,
        caps=dataclasses.replace(caps, readonly_rootfs=True),
        filesystem=FilesystemSettings("sandbox-system-v1"),
    )
    with pytest.raises(FlotillaError) as failure:
        await clock.run(platform.create(dataclasses.replace(_spec("db"), readonly_rootfs=True)))
    assert failure.value.category is ErrorCategory.INVALID and not failure.value.retryable
    assert len(requests) == 1 and requests[0]["readOnlyRootFilesystem"] is True
    await platform.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("size", ["64Mi", "67108864", "128Mi"])
async def test_tmpfs_effective_capacity_is_compared_after_normalization(
    clock: ManualClock,
    caps: Capabilities,
    size: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"id": "fs"})
        return httpx.Response(
            200,
            json={
                "id": "fs",
                "status": {"state": "Running"},
                "readOnlyRootFilesystem": False,
                "tmpfsMounts": [{"mountPath": "/tmp", "size": size, "mode": "1777", "uid": 0, "gid": 0}],
            },
        )

    platform = _platform(
        handler,
        clock,
        caps=dataclasses.replace(caps, native_tmpfs=True),
        filesystem=FilesystemSettings("sandbox-system-v1"),
    )
    spec = dataclasses.replace(_spec("db"), tmpfs_mounts=(TmpfsMount("/tmp", 64 * 1024**2),))
    handle = await clock.run(platform.create(spec))
    if size == "128Mi":
        with pytest.raises(FlotillaError, match="effective filesystem"):
            await clock.run(platform.get(handle.iid))
    else:
        assert (await clock.run(platform.get(handle.iid))).filesystem is not None
    await platform.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "echoed", "ok"),
    [
        (100663296, "100663296", True),  # the platform echoes an explicit size in extensions
        (100663296, "96Mi", True),
        (100663296, None, False),  # requested but not applied
        (100663296, "64Mi", False),
        (100663296, "lots", False),
        (None, None, True),  # the platform omits the key for its default
        (None, "8Gi", True),  # an echoed default is still the platform default
    ],
)
async def test_effective_shm_size_must_match_an_explicit_request(
    clock: ManualClock, caps: Capabilities, requested: int | None, echoed: str | None, ok: bool
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"id": "shm"})
        extensions = {"project": "p1", **({SHM_SIZE_EXTENSION: echoed} if echoed is not None else {})}
        return httpx.Response(
            200,
            json={
                "id": "shm",
                "status": {"state": "Running"},
                "readOnlyRootFilesystem": False,
                "tmpfsMounts": [],
                "extensions": extensions,
            },
        )

    platform = _platform(
        handler,
        clock,
        caps=dataclasses.replace(caps, shm_size=True),
        filesystem=FilesystemSettings("sandbox-system-v1"),
    )
    handle = await clock.run(platform.create(dataclasses.replace(_spec("db"), shm_size_bytes=requested)))
    if ok:
        assert (await clock.run(platform.get(handle.iid))).status is InstanceStatus.RUNNING
    else:
        with pytest.raises(FlotillaError, match="effective filesystem") as failure:
            await clock.run(platform.get(handle.iid))
        assert not failure.value.retryable
    await platform.aclose()


@pytest.mark.asyncio
async def test_lost_create_response_retains_filesystem_requirements_during_reconciliation(
    clock: ManualClock,
    caps: Capabilities,
) -> None:
    metadata: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            metadata.update(json.loads(request.content)["metadata"])
            raise httpx.ReadTimeout("lost create response", request=request)
        state = {
            "id": "recovered",
            "metadata": metadata,
            "status": {"state": "Running"},
            "readOnlyRootFilesystem": False,
            "tmpfsMounts": [],
        }
        return httpx.Response(200, json={"items": [state]} if request.url.path.endswith("/sandboxes") else state)

    platform = _platform(
        handler,
        clock,
        caps=dataclasses.replace(caps, readonly_rootfs=True),
        filesystem=FilesystemSettings("sandbox-system-v1"),
    )
    with pytest.raises(FlotillaError) as failure:
        await clock.run(platform.create(dataclasses.replace(_spec("db"), readonly_rootfs=True)))
    assert failure.value.category is ErrorCategory.TRANSIENT
    found = await clock.run(platform.list({"flotilla/unit": "db"}))
    assert len(found) == 1
    with pytest.raises(FlotillaError, match="effective filesystem"):
        await clock.run(platform.get(found[0].iid))
    await platform.aclose()


@pytest.mark.asyncio
async def test_internal_ingress_blocks_isolated_service_and_preserves_peer_exceptions(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    policies: dict[str, Any] = {}
    ids = iter(["sb-a", "sb-b", "sb-isolated"])
    writes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _running(request)
        body = json.loads(request.content)
        if request.method == "POST" and request.url.path == "/v1/sandboxes":
            iid = next(ids)
            policies[iid] = body["networkPolicy"]
            return httpx.Response(200, json={"id": iid})
        assert request.method == "PUT" and request.url.path.endswith("/networkpolicy")
        iid = request.url.path.split("/")[3]
        writes.append(iid)
        policies[iid] = body
        return httpx.Response(200, json={"status": "ok", "mode": "deny_all", "policy": body})

    platform = _platform(handler, clock, caps=caps, settings=NetworkSettings(link="sandbox", ingress="sandbox"))
    _skip_hosts(platform, monkeypatch)
    handles = {name: await clock.run(platform.create(_spec(name))) for name in ("a", "b", "isolated")}
    deny = {"defaultAction": "allow", "rules": [{"action": "deny", "from": "sandbox:any", "protocol": "ANY"}]}
    assert all(p == {"defaultAction": "deny", "egress": [], "ingress": deny} for p in policies.values())
    await clock.run(platform.connect(handles, _networks(default=("a", "b"))))
    assert sorted(writes) == ["sb-a", "sb-b"]  # one PUT per linked member, all sent together
    for iid, peer in [("sb-a", "sb-b"), ("sb-b", "sb-a")]:
        assert policies[iid]["egress"] == [{"action": "allow", "target": f"sandbox:{peer}"}]
        assert policies[iid]["ingress"]["rules"] == [
            {"action": "deny", "from": "sandbox:any", "protocol": "ANY", "except": [f"sandbox:{peer}"]}
        ]
    assert policies["sb-isolated"] == {"defaultAction": "deny", "egress": [], "ingress": deny}


@pytest.mark.parametrize("field", sorted(MANAGED_CREATE_FIELDS))
def test_create_fields_cannot_override_managed_fields(clock: ManualClock, caps: Capabilities, field: str) -> None:
    # Otherwise deployment config could bypass guarantees such as initial isolation, TTL and keeping
    # credentials out of instances.
    with pytest.raises(ValueError, match=field):
        _platform(lambda r: httpx.Response(200), clock, caps=caps, create_fields={field: {}})


@pytest.mark.asyncio
async def test_create_sends_the_requested_timeout(clock: ManualClock, caps: Capabilities) -> None:
    body = await _create_body(clock, caps, dataclasses.replace(_spec("db"), timeout_seconds=30))
    assert body["timeout"] == 30  # sent as is: the platform takes it as the sandbox's lifetime in seconds


@pytest.mark.asyncio
async def test_create_any_external_emits_deny_policy(clock: ManualClock, caps: Capabilities) -> None:
    body = await _create_body(clock, caps, _spec("db", ExternalPolicy(mode="any")))
    policy = body["networkPolicy"]
    assert policy["defaultAction"] == "allow"
    targets = {r["target"] for r in policy["egress"]}
    assert "10.0.0.0/16" in targets and "169.254.169.254/32" in targets  # whole sandbox range + platform range


# ───────────────────────────── Delegated routes (execd via proxy prefix) ─────────────────────────────


@pytest.mark.asyncio
async def test_exec_routes_through_proxy_prefix(clock: ManualClock, caps: Capabilities) -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/ready"):
            return httpx.Response(200)
        return httpx.Response(200, content=b'{"type":"init","text":"c"}\n\n{"type":"execution_complete"}\n\n')

    platform = _platform(_with_create(handler, "sb-1"), clock, caps=caps)
    handle = await clock.run(platform.create(_spec("db")))
    proc_spec = ProcessSpec(argv=("echo", "hi"), uid=0, gid=0, cwd="/", env={}, timeout_s=5.0)
    result = await clock.run(platform.exec(handle, proc_spec))
    assert result.exit_code == 0
    # The readiness query (once per instance), then one command request (env travels in the request envs, no env
    # file written first); both go to that instance's execd proxy prefix.
    assert paths == ["/v1/sandboxes/sb-1/proxy/44772/ready", "/v1/sandboxes/sb-1/proxy/44772/command"]


@pytest.mark.asyncio
async def test_process_logs_routes_to_execd_without_readiness_wait(clock: ManualClock, caps: Capabilities) -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.params["cursor"] == str(1 << 62):
            return httpx.Response(200, content=b"", headers={"EXECD-COMMANDS-TAIL-CURSOR": "9"})
        return httpx.Response(200, content=b"abc", headers={"EXECD-COMMANDS-TAIL-CURSOR": "9"})

    platform = _platform(_with_create(handler, "sb-1"), clock, caps=caps)
    handle = await clock.run(platform.create(_spec("db")))
    logs = await clock.run(platform.output(handle, "cmd-9", nbytes=9))
    assert logs == b"abc"
    # No readiness wait: a logs read must not wait for the exec daemon to come up.
    assert paths == ["/v1/sandboxes/sb-1/proxy/44772/command/cmd-9/logs"] * 2


@pytest.mark.asyncio
async def test_renew_delete_route_to_control_plane(clock: ManualClock, caps: Capabilities) -> None:
    from datetime import UTC, datetime

    paths: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append((request.method, request.url.path))
        return httpx.Response(204)

    platform = _platform(handler, clock, caps=caps)
    await clock.run(platform.renew("sb-1", datetime(2026, 2, 2, tzinfo=UTC)))
    await clock.run(platform.delete("sb-1"))
    assert ("POST", "/v1/sandboxes/sb-1/renew-expiration") in paths
    assert ("DELETE", "/v1/sandboxes/sb-1") in paths


# ───────────────────────────── connect and set_egress (wholesale policy replacement) ─────────────────────────────


def _networks(**networks: tuple[str, ...]) -> Topology:
    """Networks whose names are their members' service names."""
    return Topology(
        networks={
            name: LinkNetwork(members=frozenset(members), names={m: frozenset({m}) for m in members})
            for name, members in networks.items()
        }
    )


def _running(request: httpx.Request) -> httpx.Response:
    """A sandbox's detail read: Running, with a `podIP` derived from its ID."""
    iid = request.url.path.split("/")[3]
    return httpx.Response(200, json={"id": iid, "status": {"state": "Running"}, "podIP": f"10.0.1.{ord(iid[-1])}"})


def _skip_hosts(platform: OpenSandboxPlatform, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Leave `/etc/hosts` alone (covered with a fake execd below); returns the members it would be written for."""
    written: list[str] = []

    async def write(name: str, handle: InstanceHandle, lines: list[tuple[str, tuple[str, ...]]]) -> None:
        written.append(name)

    monkeypatch.setattr(platform, "_write_hosts", write)
    return written


@pytest.mark.asyncio
async def test_sandbox_link_uses_exact_topology_and_same_upstream_endpoint(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    policies: dict[str, dict[str, Any]] = {}
    ids = iter(["sb-a", "sb-b", "sb-c"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _running(request)
        if request.method == "POST" and request.url.path == "/v1/sandboxes":
            body = json.loads(request.content)
            assert all(not r["target"].startswith("sandbox:") for r in body["networkPolicy"]["egress"])
            assert body["extensions"] == {"project": "p1"}
            iid = next(ids)
            created[iid] = body["env"]["EXECD_ACCESS_TOKEN"]
            return httpx.Response(200, json={"id": iid})
        assert request.method == "PUT" and request.url.path.endswith("/networkpolicy")
        iid = request.url.path.split("/")[3]
        policies[iid] = json.loads(request.content)
        tokens[iid] = request.headers.get(EXECD_TOKEN_HEADER)
        return httpx.Response(200)

    created: dict[str, str] = {}
    tokens: dict[str, str | None] = {}
    platform = _platform(handler, clock, caps=caps, settings=NetworkSettings(link="sandbox"))
    _skip_hosts(platform, monkeypatch)
    external = ExternalPolicy(mode="allowlist", hosts=("model.example.com",))
    members = {name: await clock.run(platform.create(_spec(name, external))) for name in ("a", "b", "c")}
    await clock.run(platform.connect(members, _networks(front=("a", "b"), back=("b", "c"))))
    assert {iid: p["egress"] for iid, p in policies.items()} == {
        "sb-a": [{"action": "allow", "target": "sandbox:sb-b"}, {"action": "allow", "target": "model.example.com"}],
        "sb-b": [
            {"action": "allow", "target": "sandbox:sb-a"},
            {"action": "allow", "target": "sandbox:sb-c"},
            {"action": "allow", "target": "model.example.com"},
        ],
        "sb-c": [{"action": "allow", "target": "sandbox:sb-b"}, {"action": "allow", "target": "model.example.com"}],
    }
    for handle in members.values():
        await clock.run(platform.set_egress(handle, NONE))
    for iid, peers in {"sb-a": ["sb-b"], "sb-b": ["sb-a", "sb-c"], "sb-c": ["sb-b"]}.items():
        assert policies[iid] == {
            "defaultAction": "deny",
            "egress": [{"action": "allow", "target": f"sandbox:{peer}"} for peer in peers],
        }
    # Each policy update carries that sandbox's own execd token (upstream Docker routes it through execd).
    assert tokens == created and len(set(created.values())) == 3


@pytest.mark.asyncio
async def test_connect_replaces_policy_with_peers_and_egress_switches_both_ways(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two members on the same network; connect PUTs once each, with peer IPs and each one's egress. The Sandbox
    # objects carry no `podIP` here, so the address is read in the sandbox.
    addresses = {"sb-a": "10.0.1.10", "sb-b": "10.0.1.11"}
    ids = iter(["sb-a", "sb-b"])
    policies: dict[str, dict[str, Any]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/sandboxes" and request.method == "POST":
            return httpx.Response(200, json={"id": next(ids)})
        if request.method == "GET" and path.startswith("/v1/sandboxes/"):
            return httpx.Response(200, json={"id": path.split("/")[3], "status": {"state": "Running"}})
        if path.endswith("/networkpolicy"):
            policies[path.split("/")[3]] = json.loads(request.content)
            return httpx.Response(200)
        if path.endswith("/command"):
            iid = path.split("/")[3]
            argv = json.loads(request.content)["argv"]
            out = (
                f"default via 10.0.1.1 dev eth0 src {addresses[iid]}\n"
                if "route" in argv
                else f"2: eth0    inet {addresses[iid]}/24 scope global eth0\n"
            )
            event = json.dumps({"type": "stdout", "text": out})
            return httpx.Response(200, content=f'{event}\n\n{{"type":"execution_complete"}}\n\n'.encode())
        return httpx.Response(200, json={})

    platform = _platform(handler, clock, caps=caps)
    _skip_hosts(platform, monkeypatch)
    # a starts with no egress, b with any.
    ha = await clock.run(platform.create(_spec("a", ExternalPolicy(mode="none"))))
    hb = await clock.run(platform.create(_spec("b", ExternalPolicy(mode="any"))))
    await clock.run(platform.connect({"a": ha, "b": hb}, _networks(backend=("a", "b"))))

    assert set(policies) == {"sb-a", "sb-b"}
    # a is narrow-form deny, allowing only the peer /32 (wholesale replacement).
    assert policies["sb-a"]["defaultAction"] == "deny"
    assert policies["sb-a"]["egress"] == [{"action": "allow", "target": "10.0.1.11/32"}]
    # b is open form: it keeps external=any (defaultAction allow) and carves peer a out of the deny set.
    assert policies["sb-b"]["defaultAction"] == "allow"
    denied = {r["target"] for r in policies["sb-b"]["egress"]}
    assert all(r["action"] == "deny" for r in policies["sb-b"]["egress"])
    assert not any(ipaddress.ip_address("10.0.1.10") in ipaddress.ip_network(t) for t in denied)  # peer carved out

    baseline = policies.copy()
    policies.clear()
    await clock.run(platform.set_egress(hb, NONE))
    assert policies == {"sb-b": {"defaultAction": "deny", "egress": [{"action": "allow", "target": "10.0.1.10/32"}]}}
    policies.clear()
    await clock.run(platform.set_egress(hb, ExternalPolicy(mode="any")))
    assert policies == {"sb-b": baseline["sb-b"]}
    # Wider than it was created: a opens to any, its peer still carved out.
    policies.clear()
    await clock.run(platform.set_egress(ha, ExternalPolicy(mode="any")))
    assert policies["sb-a"]["defaultAction"] == "allow"
    assert not any(
        ipaddress.ip_address("10.0.1.11") in ipaddress.ip_network(r["target"]) for r in policies["sb-a"]["egress"]
    )


@pytest.mark.asyncio
async def test_set_egress_refuses_what_the_deployment_cannot_express_and_keeps_the_old(
    clock: ManualClock, caps: Capabilities
) -> None:
    puts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            puts.append(request.url.path)
        return httpx.Response(200, json={"id": "sb-a"})

    platform = _platform(handler, clock, caps=caps, settings=NetworkSettings(link="sandbox"))
    handle = await clock.run(platform.create(_spec("a")))
    with pytest.raises(FlotillaError) as exc:
        await clock.run(platform.set_egress(handle, ExternalPolicy(mode="any")))
    assert exc.value.category is ErrorCategory.INVALID and puts == []
    await clock.run(platform.set_egress(handle, NONE))
    assert len(puts) == 1


@pytest.mark.asyncio
async def test_connect_puts_every_member_policy_at_once(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each policy PUT costs one round trip; the group is linked in one of them, not one per member.
    ids = iter(["sb-a", "sb-b", "sb-c"])
    issued: list[float] = []
    answered: list[float] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _running(request)
        if request.method == "POST" and request.url.path == "/v1/sandboxes":
            return httpx.Response(200, json={"id": next(ids)})
        assert request.method == "PUT" and request.url.path.endswith("/networkpolicy")
        issued.append(clock.monotonic())
        await clock.sleep(5.0)
        answered.append(clock.monotonic())
        return httpx.Response(200)

    platform = _platform(handler, clock, caps=caps, settings=NetworkSettings(link="sandbox"))
    _skip_hosts(platform, monkeypatch)
    members = {name: await clock.run(platform.create(_spec(name))) for name in "abc"}
    began = clock.monotonic()
    await clock.run(platform.connect(members, _networks(default=("a", "b", "c"))))
    assert clock.monotonic() - began == pytest.approx(5.0)
    assert issued == [began] * 3 and answered == [began + 5.0] * 3  # every request went out before any returned


@pytest.mark.asyncio
async def test_connect_failure_takes_the_other_policy_puts_down_with_it(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = iter(["sb-a", "sb-b"])
    abandoned: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _running(request)
        if request.method == "POST" and request.url.path == "/v1/sandboxes":
            return httpx.Response(200, json={"id": next(ids)})
        assert request.method == "PUT" and request.url.path.endswith("/networkpolicy")
        iid = request.url.path.split("/")[3]
        if iid == "sb-b":
            return httpx.Response(404)
        try:
            await clock.sleep(30.0)
        finally:
            abandoned.append(iid)
        return httpx.Response(200)

    platform = _platform(handler, clock, caps=caps, settings=NetworkSettings(link="sandbox"))
    written = _skip_hosts(platform, monkeypatch)
    members = {name: await clock.run(platform.create(_spec(name))) for name in "ab"}
    began = clock.monotonic()
    with pytest.raises(FlotillaError) as exc:
        await clock.run(platform.connect(members, _networks(default=("a", "b"))))
    assert exc.value.stage is None and exc.value.category is ErrorCategory.NOT_FOUND
    # The rejected member fails connect at once; its peer's request is cancelled and has ended before it returns.
    assert clock.monotonic() - began == pytest.approx(0.0)
    assert abandoned == ["sb-a"] and written == []


@pytest.mark.asyncio
async def test_foreign_instance_is_not_retryable(clock: ManualClock, caps: Capabilities) -> None:
    # Instance created by another process: its labels match no create recorded here, so there is no external
    # policy and no execd access token.
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.method} {request.url.path}")
        if request.method == "GET":
            return httpx.Response(200, json={"id": "sb-a", "status": {"state": "Running"}, "metadata": {"x": "y"}})
        return httpx.Response(200)

    platform = _platform(handler, clock, caps=caps)
    proc_spec = ProcessSpec(argv=("true",), uid=0, gid=0, cwd="/", env={}, timeout_s=5.0)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(platform.exec(InstanceHandle(iid="sb-a"), proc_spec))
    assert exc.value.category is ErrorCategory.INVALID and exc.value.stage is None
    assert exc.value.retryable is False
    with pytest.raises(FlotillaError) as exc:
        await clock.run(platform.set_egress(InstanceHandle(iid="sb-a"), NONE))
    assert exc.value.stage is None
    assert exc.value.category is ErrorCategory.INVALID and exc.value.retryable is False
    assert all(not s.endswith(("/command", "/networkpolicy")) for s in sent)  # nothing went out without a token


@pytest.mark.asyncio
async def test_reconciled_instance_keeps_the_token_made_before_create(clock: ManualClock, caps: Capabilities) -> None:
    # Create response lost (transient) and core obtains the iid via reconciliation: the labels from get match
    # the token recorded before create.
    tokens: list[str] = []
    created_token: list[str] = []
    created_metadata: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/sandboxes" and request.method == "POST":
            created_token.append(json.loads(request.content)["env"]["EXECD_ACCESS_TOKEN"])
            created_metadata.update(json.loads(request.content)["metadata"])
            return httpx.Response(503)
        if path == "/v1/sandboxes/sb-lost" and request.method == "GET":
            return httpx.Response(
                200, json={"id": "sb-lost", "status": {"state": "Running"}, "metadata": created_metadata}
            )
        if path.endswith("/networkpolicy"):
            tokens.append(request.headers[EXECD_TOKEN_HEADER])
            return httpx.Response(200)
        return httpx.Response(404)

    platform = _platform(handler, clock, caps=caps)
    with pytest.raises(FlotillaError):
        await clock.run(platform.create(_spec("a", ExternalPolicy(mode="any"))))
    await clock.run(platform.set_egress(InstanceHandle(iid="sb-lost"), NONE))
    assert tokens == created_token


@pytest.mark.asyncio
async def test_address_is_the_pod_ip_without_a_command(clock: ManualClock, caps: Capabilities) -> None:
    # The address arrives with the detail read (`podIP`): nothing is run in the sandbox, later reads take the
    # cache, and delete drops it with the other records.
    proxied: list[str] = []
    deleted = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal deleted
        if "/proxy/" in request.url.path:
            proxied.append(request.url.path)
            return httpx.Response(500)
        if request.method == "GET":
            if deleted:
                return httpx.Response(404, json={"code": "NOT_FOUND"})
            return httpx.Response(200, json={"id": "sb-1", "status": {"state": "Running"}, "podIP": "10.0.1.9"})
        return httpx.Response(204)

    platform = _platform(_with_create(handler, "sb-1"), clock, caps=caps)
    handle = await clock.run(platform.create(_spec("db")))
    assert await clock.run(platform._address(handle)) == "10.0.1.9"
    assert await clock.run(platform._address(handle)) == "10.0.1.9"
    assert proxied == []
    deleted = True
    await clock.run(platform.delete("sb-1"))
    with pytest.raises(FlotillaError) as exc:  # delete clears the records: the address is asked of the platform again
        await clock.run(platform._address(handle))
    assert exc.value.category is ErrorCategory.NOT_FOUND and proxied == []


@pytest.mark.asyncio
async def test_address_is_read_inside_the_sandbox_without_a_pod_ip(clock: ManualClock, caps: Capabilities) -> None:
    commands = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal commands
        path = request.url.path
        if path.endswith("/command"):
            commands += 1
            argv = json.loads(request.content)["argv"]
            text = "default via 10.0.1.1 dev eth0" if "route" in argv else "2: eth0 inet 10.0.1.9/24 scope global eth0"
            event = json.dumps({"type": "stdout", "text": text})
            return httpx.Response(200, content=f'{event}\n\n{{"type":"execution_complete"}}\n\n'.encode())
        if request.method == "GET" and not path.endswith("/ready"):
            return httpx.Response(200, json={"id": "sb-1", "status": {"state": "Running"}})
        return httpx.Response(200)

    platform = _platform(_with_create(handler, "sb-1"), clock, caps=caps)
    handle = await clock.run(platform.create(_spec("db")))
    assert await clock.run(platform._address(handle)) == "10.0.1.9"
    assert await clock.run(platform._address(handle)) == "10.0.1.9"
    assert commands == 2  # one route + one addr; the second read hits the cache


# ───────────────────────────── connect: /etc/hosts ─────────────────────────────

SYSTEM_HOSTS = b"127.0.0.1\tlocalhost\n10.99.0.1\tsandbox-host\n"


class _HostsExecd:
    """Each instance's `/etc/hosts`, read and written in memory; `rewrite` is what the platform adds on write."""

    def __init__(self, rewrite: bytes = b"") -> None:
        self.files: dict[str, bytes] = {}
        self.rewrite = rewrite

    def of(self, iid: str) -> Any:
        execd = self

        class _One:
            async def read_file(self, path: str) -> bytes:
                return execd.files.get(iid, SYSTEM_HOSTS)

            async def write_file(self, path: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
                assert (path, mode, uid, gid) == ("/etc/hosts", 0o644, 0, 0)
                execd.files[iid] = data + execd.rewrite

        return _One()


def _hosts_platform(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch, ids: str, *, rewrite: bytes = b""
) -> tuple[OpenSandboxPlatform, _HostsExecd, list[str]]:
    gets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            gets.append(request.url.path)
            return _running(request)
        return httpx.Response(200)

    platform = _platform(_with_create(handler, *ids.split()), clock, caps=caps)
    execd = _HostsExecd(rewrite)

    async def execd_of(iid: str, **_: object) -> Any:
        return execd.of(iid)

    async def tool(iid: str) -> None:
        pass

    monkeypatch.setattr(platform, "_execd_of", execd_of)
    monkeypatch.setattr(platform, "_tool", tool)
    return platform, execd, gets


@pytest.mark.asyncio
async def test_connect_writes_peer_names_and_keeps_the_system_entries(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform, execd, _ = _hosts_platform(clock, caps, monkeypatch, "sb-a sb-b sb-c")
    members = {name: await clock.run(platform.create(_spec(name))) for name in "abc"}
    topology = dataclasses.replace(
        _networks(front=("a", "b"), back=("b", "c")), extra_hosts={"a": {"license": "10.9.9.9"}}
    )
    await clock.run(platform.connect(members, topology))
    a, b, c = (execd.files[f"sb-{n}"].decode() for n in "abc")
    assert all(text.startswith(SYSTEM_HOSTS.decode()) for text in (a, b, c))
    # Names only from shared networks; `extra_hosts` only for the member that declared them.
    assert "\ta\n" in a and "\tb\n" in a and "\tc\n" not in a and "10.9.9.9\tlicense\n" in a
    assert all(f"\t{n}\n" in b for n in "abc") and "license" not in b
    assert "\ta\n" not in c and "\tb\n" in c


@pytest.mark.asyncio
async def test_lone_instance_looks_nothing_up_and_writes_only_extra_hosts(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform, execd, gets = _hosts_platform(clock, caps, monkeypatch, "sb-a sb-b")
    plain = {"a": await clock.run(platform.create(_spec("a")))}
    await clock.run(platform.connect(plain, _networks(default=("a",))))
    assert execd.files == {}
    declared = {"b": await clock.run(platform.create(_spec("b")))}
    topology = dataclasses.replace(_networks(default=("b",)), extra_hosts={"b": {"license": "10.9.9.9"}})
    await clock.run(platform.connect(declared, topology))
    content = execd.files["sb-b"].decode()
    assert "10.9.9.9\tlicense\n" in content
    assert "\tb\n" not in content  # its own name is left to platform DNS
    assert gets == []  # no address was asked for


@pytest.mark.asyncio
async def test_hosts_readback_mismatch_fails(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform, _, _ = _hosts_platform(clock, caps, monkeypatch, "sb-a sb-b", rewrite=b"# platform rewrote me\n")
    members = {name: await clock.run(platform.create(_spec(name))) for name in "ab"}
    with pytest.raises(FlotillaError) as exc:
        await clock.run(platform.connect(members, _networks(default=("a", "b"))))
    assert exc.value.category is ErrorCategory.INVALID and exc.value.service in {"a", "b"}


@pytest.mark.asyncio
async def test_aclose_closes_shared_client(clock: ManualClock, caps: Capabilities) -> None:
    platform = _platform(lambda r: httpx.Response(200, json={}), clock, caps=caps)
    await platform.aclose()
    with pytest.raises(RuntimeError):
        await platform.delete("sb-1")  # client already closed


# ───────────────────────────── execd settings flow through to exec and files ─────────────────────────────


@pytest.mark.asyncio
async def test_execd_settings_reach_command_and_upload(clock: ManualClock, caps: Capabilities) -> None:
    seen: list[tuple[str, dict[str, object] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.url.path.endswith("/command") else None
        seen.append((request.url.path, body))
        if body is not None:
            return httpx.Response(200, content=b'{"type":"execution_complete"}\n\n')
        return httpx.Response(200)

    platform = _platform(_with_create(handler, "sb-1"), clock, caps=caps)
    handle = await clock.run(platform.create(_spec("db")))
    proc_spec = ProcessSpec(argv=("mkdir", "-p", "/x"), uid=0, gid=0, cwd="/", env={}, timeout_s=5.0)
    await clock.run(platform.exec(handle, proc_spec))
    await clock.run(platform.write_file(handle, "/etc/hosts", b"x", mode=0o644, uid=0, gid=0))
    prefix = "/v1/sandboxes/sb-1/proxy/44772"
    assert [path for path, _ in seen] == [
        f"{prefix}/ready",
        f"{prefix}/command",
        f"{prefix}/v1/filesystem/0/0/files/upload",
    ]
    command = seen[1][1]
    assert isinstance(command, dict)
    argv = command["argv"]
    assert "command" not in command and isinstance(argv, list) and argv[:2] == [BUSYBOX, "sh"]


# ───────────────────────────── execd readiness and proxy routes ─────────────────────────────

PROXY = "/v1/sandboxes/sb-1/proxy/44772"
ROUTE_NOT_ACTIVE = httpx.Response(409, text="sandbox route not active")
ROUTE_NOT_FOUND = httpx.Response(404, text="sandbox route not found\n")


def _command_ok(*events: dict[str, object]) -> httpx.Response:
    text = "".join(f"{json.dumps(event)}\n\n" for event in events)
    return httpx.Response(200, content=text.encode())


def _execd_ready(path: str) -> httpx.Response:
    """execd's answers once it is up: a started process, its status, an upload, and a download."""
    if path.endswith("/command"):
        return _command_ok({"type": "init", "text": "cmd"}, {"type": "execution_complete"})
    if "/command/status/" in path:
        return httpx.Response(200, json={"running": False, "exit_code": 0})
    if path.endswith("/files/download"):
        return httpx.Response(200, content=b"x")
    return httpx.Response(200)


@pytest.mark.asyncio
async def test_first_request_to_an_instance_waits_for_execd(clock: ManualClock, caps: Capabilities) -> None:
    # The platform reports Running before the proxy route is active and before the guest's execd answers, and a
    # command is never retried: the first request to an instance waits for `/ready`, once per instance.
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        sent.append(f"{request.method} {path}")
        if path.endswith("/ready"):
            return ROUTE_NOT_ACTIVE if len(sent) <= 2 else httpx.Response(200)
        return _execd_ready(path)

    platform = _platform(_with_create(handler, "sb-1"), clock, caps=caps)
    handle = await clock.run(platform.create(_spec("db")))
    await clock.run(platform.exec(handle, ProcessSpec(("true",), 0, 0, "/", {}, 5)))
    assert sent == [f"GET {PROXY}/ready"] * 3 + [f"POST {PROXY}/command"]
    assert clock.monotonic() == pytest.approx(2.0)  # two refused readiness queries, one second apart
    await clock.run(platform.write_file(handle, "/tmp/f", b"x", mode=0o644, uid=0, gid=0))
    await clock.run(platform.read_file(handle, "/tmp/f"))
    pid = await clock.run(platform.spawn(handle, ProcessSpec(("sleep", "1"), 0, 0, "/", {}, None)))
    await clock.run(platform.status(handle, pid))
    assert pid == "cmd"
    assert sent[4:] == [
        f"POST {PROXY}/v1/filesystem/0/0/files/upload",
        f"GET {PROXY}/files/download",
        f"POST {PROXY}/command",
        f"GET {PROXY}/command/status/cmd",
    ]


@pytest.mark.asyncio
async def test_readiness_wait_is_bounded(clock: ManualClock, caps: Capabilities) -> None:
    # An exhausted budget lets the request through: its own error says more than a readiness timeout.
    queries = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal queries
        if request.url.path.endswith("/ready"):
            queries += 1
            return ROUTE_NOT_ACTIVE
        return _execd_ready(request.url.path)

    platform = _platform(_with_create(handler, "sb-1"), clock, caps=caps)
    handle = await clock.run(platform.create(_spec("db")))
    result = await clock.run(platform.exec(handle, ProcessSpec(("true",), 0, 0, "/", {}, 5)))
    assert result.exit_code == 0 and queries == 31 and clock.monotonic() == pytest.approx(30.0)


@pytest.mark.asyncio
async def test_stop_confirmation_does_not_wait_for_execd(clock: ManualClock, caps: Capabilities) -> None:
    # Confirming a stop answers while execd is down; it does not queue behind the readiness wait.
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        sent.append(f"{request.method} {path}")
        if path.startswith(f"{PROXY}/command"):
            stopped = any(line.startswith("DELETE") for line in sent)
            return httpx.Response(200, json={"running": not stopped, "exit_code": 143 if stopped else None})
        return ROUTE_NOT_ACTIVE

    platform = _platform(_with_create(handler, "sb-1"), clock, caps=caps)
    handle = await clock.run(platform.create(_spec("db")))
    await clock.run(platform.stop_process(handle, "cmd", timeout=5))
    assert sent == [f"DELETE {PROXY}/command", f"GET {PROXY}/command/status/cmd"]


@pytest.mark.asyncio
async def test_deleted_sandbox_is_not_found_through_the_proxy(clock: ManualClock, caps: Capabilities) -> None:
    # A deleted sandbox gets the proxy's plain-text 404. Like every 404 it is `not_found` at once, with no detail
    # read: stop confirmation sees a lost record and a command fails as `not_found`, never as an unknown outcome.
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.method} {request.url.path}")
        return ROUTE_NOT_FOUND

    platform = _platform(_with_create(handler, "sb-1"), clock, caps=caps)
    handle = await clock.run(platform.create(_spec("db")))
    assert (await clock.run(platform.status(handle, "cmd"))).found is False
    with pytest.raises(FlotillaError) as error:
        await clock.run(platform.exec(handle, ProcessSpec(("hang",), 0, 0, "/", {}, 5)))
    assert error.value.category is ErrorCategory.NOT_FOUND and not error.value.retryable
    # The message carries the request's path, which starts at the proxy prefix.
    assert str(error.value) == f"POST {PROXY.removeprefix('/v1')}/command: HTTP 404"
    assert sent == [f"GET {PROXY}/command/status/cmd", f"GET {PROXY}/ready", f"POST {PROXY}/command"]
    assert clock.monotonic() == 0.0


# ───────────────────────────── execd access token ─────────────────────────────


@pytest.mark.asyncio
async def test_each_instance_gets_own_token_on_every_execd_request(clock: ManualClock, caps: Capabilities) -> None:
    from datetime import UTC, datetime

    created: dict[str, str] = {}
    seen: list[tuple[str, str, str | None]] = []
    ids = iter(["sb-a", "sb-b"])

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        token = request.headers.get(EXECD_TOKEN_HEADER)
        if path == "/v1/sandboxes" and request.method == "POST":
            iid = next(ids)
            created[iid] = json.loads(request.content)["env"]["EXECD_ACCESS_TOKEN"]
            assert token is None
            return httpx.Response(200, json={"id": iid})
        seen.append((path.split("/")[3], path, token))
        if path.endswith("/command"):
            return httpx.Response(200, content=b'{"type":"execution_complete"}\n\n')
        if "/command/status/" in path:
            return httpx.Response(200, json={"running": False, "exit_code": 0})
        if path.endswith("/files/download"):
            return httpx.Response(200, content=b"x")
        return httpx.Response(200, json={})

    platform = _platform(handler, clock, caps=caps)
    ha = await clock.run(platform.create(_spec("a")))
    hb = await clock.run(platform.create(_spec("b")))
    assert created["sb-a"] != created["sb-b"]
    proc_spec = ProcessSpec(argv=("true",), uid=0, gid=0, cwd="/", env={}, timeout_s=5.0)
    for handle in (ha, hb):
        await clock.run(platform.exec(handle, proc_spec))
        await clock.run(platform.write_file(handle, "/tmp/f", b"x", mode=0o644, uid=0, gid=0))
        await clock.run(platform.read_file(handle, "/tmp/f"))
    await clock.run(platform.renew("sb-a", datetime(2030, 1, 1, tzinfo=UTC)))
    execd = [(iid, token) for iid, rest, token in seen if "proxy/44772" in rest]
    assert {iid for iid, _ in execd} == {"sb-a", "sb-b"}
    assert all(token == created[iid] for iid, token in execd)
    control = [token for _, rest, token in seen if "proxy/44772" not in rest]
    assert control and all(token is None for token in control)  # control-plane requests carry no execd token


@pytest.mark.asyncio
async def test_missing_id_error_does_not_echo_token(clock: ManualClock, caps: Capabilities) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        echoed = json.loads(request.content)["env"]
        return httpx.Response(200, json={"env": echoed, "state": "pending"})  # platform echoes env back but omits id

    platform = _platform(handler, clock, caps=caps)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(platform.create(_spec("db")))
    assert "instance ID" in str(exc.value) and "EXECD_ACCESS_TOKEN" not in str(exc.value)


# ───────────────────────────── Placement groups ─────────────────────────────


@pytest.mark.asyncio
async def test_group_written_to_configured_extension(clock: ManualClock, caps: Capabilities) -> None:
    grouped = dataclasses.replace(_spec("db"), group="g-1")
    body = await _create_body(clock, caps, grouped, group_extension="sandboxGroup")
    assert body["extensions"] == {"project": "p1", "sandboxGroup": "g-1"}
    # Not written for ungrouped instances, or when the deployment has no co-scheduling configured.
    assert (
        "sandboxGroup"
        not in (await _create_body(clock, caps, _spec("db"), group_extension="sandboxGroup"))["extensions"]
    )
    assert (await _create_body(clock, caps, grouped))["extensions"] == {"project": "p1"}


def test_extensions_cannot_preset_group_key(clock: ManualClock, caps: Capabilities) -> None:
    with pytest.raises(ValueError, match="sandboxGroup"):
        _platform(
            lambda r: httpx.Response(200),
            clock,
            caps=caps,
            extensions={"project": "p1", "sandboxGroup": "fixed"},
            group_extension="sandboxGroup",
        )


@pytest.mark.asyncio
async def test_long_command_cannot_starve_lifecycle_or_status(caps: Capabilities) -> None:
    import asyncio
    import contextlib

    from flotilla.platform.base import ExecAttempt
    from flotilla.platform.clock import SystemClock

    entered = asyncio.Event()
    release = asyncio.Event()
    writers: set[asyncio.StreamWriter] = set()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.add(writer)
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            first, *headers = header.decode().split("\r\n")
            _method, path, _ = first.split()
            length = next((int(h.split(":", 1)[1]) for h in headers if h.lower().startswith("content-length:")), 0)
            if length:
                await reader.readexactly(length)
            if path.endswith("/command"):
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
                writer.write(b'{"type":"init","text":"long-command"}\n\n')
                await writer.drain()
                entered.set()
                await release.wait()
                return
            if "/command/status/" in path:
                data: dict[str, object] = {"running": True, "exit_code": None}
            else:
                data = {"id": "pool-test", "status": {"state": "Running"}}
            body = json.dumps(data).encode()
            writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            writers.discard(writer)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    platform = build(
        endpoint=f"http://127.0.0.1:{port}",
        credential="test",
        clock=SystemClock(),
        settings=SETTINGS,
        storage=HOST_STORAGE,
        caps=caps,
        max_connections=1,
        timeout=httpx.Timeout(1, pool=0.1),
    )
    command = None
    try:
        handle = await platform.create(_spec("main"))
        command = asyncio.create_task(
            platform.exec(handle, ProcessSpec(("hang",), 0, 0, "/", {}, 30), attempt=ExecAttempt())
        )
        async with asyncio.timeout(2):
            await entered.wait()
            assert (await platform.get(handle.iid)).iid == handle.iid
            assert (await platform.status(handle, "long-command")).running
    finally:
        if command is not None:
            command.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await command
        release.set()
        await platform.aclose()
        server.close()
        await server.wait_closed()
        async with asyncio.timeout(2):
            while writers:
                await asyncio.sleep(0.001)


@pytest.mark.asyncio
async def test_user_commands_open_a_fresh_connection_each(caps: Capabilities) -> None:
    """The workload pool keeps no idle connections, so every user command connects anew.

    A reused connection can stay pinned to a proxy backend that stopped answering; every command sent over it then
    waits for a status line that never arrives (the `phases=` marks in the execd end log locate that case).
    """
    import asyncio

    from flotilla.platform.base import ExecAttempt
    from flotilla.platform.clock import SystemClock

    paths_by_connection: list[list[str]] = []
    writers: set[asyncio.StreamWriter] = set()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.add(writer)
        paths: list[str] = []
        paths_by_connection.append(paths)
        try:
            while True:
                header = await reader.readuntil(b"\r\n\r\n")
                first, *headers = header.decode().split("\r\n")
                _method, path, _ = first.split()
                length = next((int(h.split(":", 1)[1]) for h in headers if h.lower().startswith("content-length:")), 0)
                if length:
                    await reader.readexactly(length)
                paths.append(path)
                body = (
                    b'{"type":"init","text":"cmd"}\n\n{"type":"execution_complete"}\n\n'
                    if path.endswith("/command")
                    else json.dumps({"id": "fresh-connection", "status": {"state": "Running"}}).encode()
                )
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            writers.discard(writer)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    platform = build(
        endpoint=f"http://127.0.0.1:{port}",
        credential="test",
        clock=SystemClock(),
        settings=SETTINGS,
        storage=HOST_STORAGE,
        caps=caps,
    )
    try:
        handle = await platform.create(_spec("main"))
        for _ in range(2):
            result = await platform.exec(handle, ProcessSpec(("true",), 0, 0, "/", {}, 30), attempt=ExecAttempt())
            assert result.exit_code == 0
            # A user's background start is a user command as well: not the trial's own service start.
            pid = await platform.spawn(handle, ProcessSpec(("true",), 0, 0, "/", {}, None), attempt=ExecAttempt())
            assert pid == "cmd"
        commands = [paths for paths in paths_by_connection if any(path.endswith("/command") for path in paths)]
        assert len(commands) == 4
        assert all(len(paths) == 1 for paths in commands)  # each command on a connection of its own
    finally:
        await platform.aclose()
        server.close()
        await server.wait_closed()
        async with asyncio.timeout(2):
            while writers:
                await asyncio.sleep(0.001)


@pytest.mark.asyncio
async def test_reconciliation_keeps_tokens_of_repeated_creates_distinct(clock: ManualClock, caps: Capabilities) -> None:
    created: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/sandboxes":
            created.append(json.loads(request.content))
            return httpx.Response(503)
        if request.url.path == "/v1/sandboxes":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": str(i), "metadata": body["metadata"], "status": {"state": "Running"}}
                        for i, body in reversed(list(enumerate(created)))
                    ]
                },
            )
        if request.url.path.endswith("/command"):
            iid = int(request.url.path.split("/")[3])
            assert request.headers[EXECD_TOKEN_HEADER] == created[iid]["env"]["EXECD_ACCESS_TOKEN"]
            return httpx.Response(200, content=b'{"type":"execution_complete"}\n')
        return httpx.Response(200)

    platform = _platform(handler, clock, caps=caps)
    for _ in range(2):
        with pytest.raises(FlotillaError):
            await clock.run(platform.create(_spec("same-labels")))
    listed = await platform.list({"flotilla/unit": "same-labels"})
    for state in listed:
        exec_ = platform.exec(InstanceHandle(state.iid), ProcessSpec(("true",), 0, 0, "/", {}, 1))
        assert (await clock.run(exec_)).exit_code == 0
        await platform.delete(state.iid)
    assert not platform._pending
    # Failed creations that never appear can be forgotten only after the owning sweep completes.
    with pytest.raises(FlotillaError):
        await clock.run(platform.create(_spec("not-visible")))
    platform.forget_creates({"flotilla/unit": "not-visible"})
    assert not platform._pending
    await platform.aclose()


@pytest.mark.asyncio
async def test_devices_are_per_instance_extensions_on_the_privileged_runtime(
    clock: ManualClock, caps: Capabilities
) -> None:
    # Device evidence is decided at admission; here the compiled request is what matters.
    spec = dataclasses.replace(_spec("vm"), privileged=True, devices=frozenset({"tun", "kvm"}))
    kwargs: dict[str, Any] = {"privileged_extensions": {"runtimeClassName": "sysbox-runc"}}
    caps = dataclasses.replace(caps, privileged=True, devices=frozenset({"kvm", "tun"}))
    body = await _create_body(clock, caps, spec, **kwargs)
    assert body["extensions"] == {"project": "p1", "runtimeClassName": "sysbox-runc", "kvm": "true", "tun": "true"}
    plain = await _create_body(clock, caps, dataclasses.replace(spec, devices=frozenset()), **kwargs)
    assert plain["extensions"] == {"project": "p1", "runtimeClassName": "sysbox-runc"}


@pytest.mark.parametrize("field", ["extensions", "privileged_extensions"])
@pytest.mark.parametrize("key", ["kvm", "tun"])
def test_static_extensions_cannot_set_device_keys(clock: ManualClock, caps: Capabilities, field: str, key: str) -> None:
    kwargs: dict[str, Any] = {field: {key: "true"}}
    with pytest.raises(ValueError, match=key):
        _platform(lambda r: httpx.Response(200), clock, caps=caps, **kwargs)


@pytest.mark.asyncio
async def test_a_service_instance_gets_busybox_before_its_first_command_and_its_main_process_on_start(
    clock: ManualClock, caps: Capabilities
) -> None:
    """A unit is created with the backend's placeholder; BusyBox is written once before the first command, and
    `start` runs the main process as an execd background command that `state` then reports on."""
    requests: list[tuple[str, str]] = []
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/sandboxes/sb-1/proxy/44772")
        requests.append((request.method, path))
        if path == "/ready":
            return httpx.Response(200)
        if path == "/command" and request.method == "POST":
            body = json.loads(request.content)
            bodies.append(body)
            if body.get("background"):
                return httpx.Response(200, content=b'{"type":"init","text":"main-1"}\n\n')
            return httpx.Response(200, content=b'{"type":"init","text":"c"}\n\n{"type":"execution_complete"}\n\n')
        if path.startswith("/command/status/"):
            return httpx.Response(200, json={"running": True})
        return httpx.Response(200, json={})

    sent: list[dict[str, object]] = []

    def create(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sandboxes" and request.method == "POST":
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"id": "sb-1"})
        return handler(request)

    platform = _platform(create, clock, caps=caps)
    main = MainProcess(("serve", "--port", "80"), 1000, 1000, "/app", {"MODE": "prod"})
    spec = dataclasses.replace(_spec("web"), entrypoint=(), main=main)
    handle = await clock.run(platform.create(spec))
    assert sent[0]["entrypoint"] == ["tail", "-f", "/dev/null"]
    assert "MODE" not in json.dumps(sent[0])  # the main process's env is not part of the create request
    assert await clock.run(platform.state(handle)) == MainState("created")
    proc = ProcessSpec(argv=("true",), uid=0, gid=0, cwd="/", env={}, timeout_s=5.0)
    await clock.run(platform.exec(handle, proc))
    await clock.run(platform.exec(handle, proc))
    files = [path for method, path in requests if path.endswith(("/directories", "/files/upload"))]
    assert len(files) == 2  # the directory and the binary, once
    assert requests.index(("POST", "/command")) > max(requests.index((m, p)) for m, p in requests if p in files)
    await clock.run(platform.start(handle))
    assert bodies[-1].get("background") and "serve" in json.dumps(bodies[-1])
    assert await clock.run(platform.state(handle)) == MainState("running")


# ───────────────────────────── start: volumes writable by their writers ─────────────────────────────


def _volume(writers: set[tuple[int, int]], *, key: str = "launches/L/t/data", target: str = "/data") -> SharedVolume:
    return SharedVolume(key=key, mount_path=target, read_only=False, writers=frozenset(writers))


class _Commands:
    """Records the root commands a start runs, answering `ls` with `listing`."""

    def __init__(self, platform: OpenSandboxPlatform, monkeypatch: pytest.MonkeyPatch, listing: str = "") -> None:
        self.argv: list[tuple[str, tuple[str, ...]]] = []
        self.listing = listing
        self.fail = False

        async def exec_(handle: InstanceHandle, proc: ProcessSpec, **_: object) -> ExecResult:
            self.argv.append((handle.iid, proc.argv[1:] if proc.argv[0] == BUSYBOX else proc.argv))
            assert (proc.uid, proc.gid) == (0, 0)
            if self.fail:
                return ExecResult(1, b"", b"Operation not permitted")
            return ExecResult(0, self.listing.encode() if "ls" in proc.argv else b"", b"")

        monkeypatch.setattr(platform, "exec", exec_)


async def _started(
    platform: OpenSandboxPlatform, clock: ManualClock, *mounts: SharedVolume, privileged: bool = False
) -> InstanceHandle:
    spec = dataclasses.replace(_spec("db"), entrypoint=(), main=None, mounts=mounts, privileged=privileged)
    handle = await clock.run(platform.create(spec))
    await clock.run(platform.start(handle))
    return handle


def _ids(*ids: str) -> Handler:
    return _with_create(lambda request: httpx.Response(200, json={}), *ids)


@pytest.mark.asyncio
async def test_one_writer_owns_the_mount_directory_once_per_volume(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = _platform(_ids("sb-a", "sb-b"), clock, caps=caps)
    commands = _Commands(platform, monkeypatch)
    volume = _volume({(33, 33)})
    await _started(platform, clock, volume, SharedVolume(key="ro", mount_path="/ro", read_only=True))
    await _started(platform, clock, volume)  # another instance mounting the same volume: already done
    assert commands.argv == [("sb-a", ("chown", "33:33", "--", "/data"))]


@pytest.mark.asyncio
async def test_a_declared_owner_needs_no_command(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = _platform(_ids("sb-a"), clock, caps=caps, volume_ownership=("ordinary",))
    commands = _Commands(platform, monkeypatch)
    await _started(platform, clock, _volume({(33, 33)}))
    assert commands.argv == []


@pytest.mark.asyncio
async def test_several_writers_open_the_volume_except_execds_output_directory(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A unit mounting the volume at /tmp has execd's command-output directory at its top level: opened to every
    identity, it makes execd refuse every command in that unit."""
    platform = _platform(_ids("sb-a"), clock, caps=caps, volume_ownership=("ordinary",))
    commands = _Commands(platform, monkeypatch, listing="opensandbox-execd\nconfig.txt\ndata\n")
    await _started(platform, clock, _volume({(2000, 2000), (1000, 1000)}, target="/tmp"))
    assert [argv for _, argv in commands.argv] == [
        ("chown", "1000:1000", "--", "/tmp"),
        ("chmod", "a+rwX", "--", "/tmp"),
        ("ls", "-1A", "--", "/tmp"),
        ("chmod", "-R", "a+rwX", "--", "/tmp/config.txt"),
        ("chmod", "-R", "a+rwX", "--", "/tmp/data"),
    ]


@pytest.mark.asyncio
async def test_a_privileged_runtime_writer_opens_the_volume_even_where_ownership_is_declared(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Root of a privileged runtime is not the storage owner: one writer is not enough there."""
    platform = _platform(_ids("sb-a", "sb-b"), clock, caps=caps, volume_ownership=("ordinary", "privileged"))
    commands = _Commands(platform, monkeypatch)
    volume = _volume({(33, 33)})
    await _started(platform, clock, volume)  # ordinary and declared: nothing
    await _started(platform, clock, volume, privileged=True)
    assert [argv for _, argv in commands.argv][:2] == [
        ("chown", "33:33", "--", "/data"),
        ("chmod", "a+rwX", "--", "/data"),
    ]
    assert {iid for iid, _ in commands.argv} == {"sb-b"}


@pytest.mark.asyncio
async def test_a_failed_grant_fails_the_start_and_is_tried_again(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = _platform(_ids("sb-a"), clock, caps=caps)
    commands = _Commands(platform, monkeypatch)
    commands.fail = True
    spec = dataclasses.replace(_spec("db"), entrypoint=(), main=None, mounts=(_volume({(33, 33)}),))
    handle = await clock.run(platform.create(spec))
    with pytest.raises(FlotillaError, match="exited 1"):
        await clock.run(platform.start(handle))
    commands.fail = False
    await clock.run(platform.start(handle))
    assert [argv for _, argv in commands.argv] == [("chown", "33:33", "--", "/data")] * 2


# ───────────────────────────── start: the main process's working directory ─────────────────────────────


@pytest.mark.asyncio
async def test_start_makes_a_missing_working_directory_like_docker(
    clock: ManualClock, caps: Capabilities, monkeypatch: pytest.MonkeyPatch
) -> None:
    """execd refuses a cwd that does not exist, where Docker creates it before the entrypoint starts."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/sandboxes/sb-1/proxy/44772")
        if path == "/ready":
            return httpx.Response(200)
        if path == "/command" and request.method == "POST":
            if json.loads(request.content).get("background"):
                return httpx.Response(200, content=b'{"type":"init","text":"main-1"}\n\n')
            return httpx.Response(200, content=b'{"type":"init","text":"c"}\n\n{"type":"execution_complete"}\n\n')
        if path.startswith("/command/status/"):
            return httpx.Response(200, json={"running": True})
        return httpx.Response(200, json={})

    platform = _platform(_with_create(handler, "sb-1"), clock, caps=caps)
    commands = _Commands(platform, monkeypatch)
    main = MainProcess(("serve", "--port", "80"), 1000, 1000, "/workspace", {"MODE": "prod"})
    spec = dataclasses.replace(_spec("web"), entrypoint=(), main=main)
    handle = await clock.run(platform.create(spec))
    await clock.run(platform.start(handle))
    assert commands.argv == [("sb-1", ("mkdir", "-p", "-m", "755", "--", "/workspace"))]
    assert await clock.run(platform.state(handle)) == MainState("running")
