"""The Docker backend against a real local daemon: whole runs, egress, isolation, expiry and cleanup.

Opt-in, outside the default test paths: `python -m pytest tests/docker`. Skipped unless the daemon answers on
`FLOTILLA_DOCKER_SOCKET` (default `/var/run/docker.sock`). The images named by `FLOTILLA_DOCKER_IMAGE` (default
`python:3.12-slim`) must already be in the daemon; nothing is pulled.

Bind sources must be paths the daemon sees: `FLOTILLA_DOCKER_SHARED` names a directory with the same path for
the daemon and for these tests (default: pytest's temporary directory, right when the tests run on the Docker
host itself). The egress tests listen on the test process's own host; run them on the Docker host or in a
container with `--network host`.

Everything a test creates carries a label unique to the test, and is deleted, and checked to be gone, at its end.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from flotilla import Flotilla, PlatformConfig, RunConfig
from flotilla.flow.oracle import OracleHarness
from flotilla.platform.base import (
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    InstanceSpec,
    LinkNetwork,
    MainProcess,
    Platform,
    ProcessSpec,
    Resources,
    SecurityOptions,
    Topology,
)
from flotilla.platform.clock import SystemClock

SOCKET = os.environ.get("FLOTILLA_DOCKER_SOCKET", "/var/run/docker.sock")
IMAGE = os.environ.get("FLOTILLA_DOCKER_IMAGE", "python:3.12-slim")
TEST_LABEL = "flotilla-docker-test"
NETWORK_LABEL = "flotilla.docker/network"


def _daemon() -> httpx.Client:
    return httpx.Client(transport=httpx.HTTPTransport(uds=SOCKET), base_url="http://docker/v1.44", timeout=30)


def _reachable() -> bool:
    try:
        with _daemon() as client:
            return client.get("/_ping").status_code == 200 and client.get(f"/images/{IMAGE}/json").status_code == 200
    except (httpx.HTTPError, OSError):
        return False


pytestmark = pytest.mark.skipif(not _reachable(), reason=f"no Docker daemon with {IMAGE} at {SOCKET}")


def _listed(kind: str, filters: dict[str, list[str]]) -> list[dict[str, Any]]:
    params = {"filters": json.dumps(filters)} | ({"all": "1"} if kind == "containers" else {})
    with _daemon() as client:
        result: list[dict[str, Any]] = client.get(
            f"/{kind}" + ("/json" if kind == "containers" else ""), params=params
        ).json()
    return result


def _remove_labelled(filters: dict[str, list[str]]) -> None:
    with _daemon() as client:
        for item in _listed("containers", filters):
            client.delete(f"/containers/{item['Id']}", params={"force": "1", "v": "1"})
        for item in _listed("networks", filters):
            client.delete(f"/networks/{item['Id']}")


@pytest.fixture
def shared(tmp_path: Path) -> Iterator[Path]:
    base = os.environ.get("FLOTILLA_DOCKER_SHARED")
    root = Path(base) / uuid.uuid4().hex if base else tmp_path / "shared"
    root.mkdir(parents=True)
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _config(shared: Path) -> PlatformConfig:
    return PlatformConfig.from_mapping(
        {
            "backend": "docker",
            "backends": {"docker": {"socket": SOCKET}},
            "storage": {"volumes": "host", "host_path": str(shared), "sandbox": {"image": IMAGE}},
            "platform": {"list_visibility_s": 1.0},
        }
    )


# Whole runs through the public client


def _task(base: Path, compose: str | None = None) -> Path:
    task = base / "task"
    (task / "solution").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "environment").mkdir()
    (task / "instruction.md").write_text("Write the answer.\n")
    (task / "task.toml").write_text(f'[environment]\ndocker_image = "{IMAGE}"\ncpus = 1\nmemory_mb = 512\n')
    if compose is not None:
        (task / "environment/docker-compose.yaml").write_text(compose)
    return task


async def _run(shared: Path, task: Path, out: Path) -> dict[str, float]:
    """Run `task` with its reference solution; the client's exit raises unless its cleanup report is clean, and
    nothing the run created is left: no container of any launch, no network of this backend."""
    containers = {c["Id"] for c in _listed("containers", {"label": ["flotilla/launch"]})}
    networks = {n["Id"] for n in _listed("networks", {"label": [NETWORK_LABEL]})}
    async with Flotilla(_config(shared)) as client:
        verdict = await client.run(
            task, RunConfig(run_id="docker-e2e", output_dir=out, harnesses={"main": OracleHarness(task)})
        )
    assert {c["Id"] for c in _listed("containers", {"label": ["flotilla/launch"]})} <= containers
    assert {n["Id"] for n in _listed("networks", {"label": [NETWORK_LABEL]})} <= networks
    assert verdict.status == "scored", (verdict.phase, verdict.origin, verdict.reason)
    return dict(verdict.rewards or {})


@pytest.mark.asyncio
async def test_a_single_service_task_runs_and_is_scored(shared: Path, tmp_path: Path) -> None:
    task = _task(tmp_path)
    (task / "solution/solve.sh").write_text("#!/bin/bash\necho 42 > /tmp/answer\n")
    (task / "tests/test.sh").write_text(
        "#!/bin/bash\nmkdir -p /logs/verifier\n"
        'if [ "$(cat /tmp/answer)" = 42 ]; then echo 1 > /logs/verifier/reward.txt; '
        "else echo 0 > /logs/verifier/reward.txt; fi\n"
    )
    assert await _run(shared, task, tmp_path / "out") == {"reward": 1.0}


TWO_SERVICES = """\
services:
  main:
    image: {image}
    command: ["sleep", "infinity"]
    volumes: ["data:/data"]
  db:
    image: {image}
    user: "1000:1000"
    command: ["sh", "-c", "echo shared >/data/note && exec python -m http.server -d /data 8000"]
    volumes: ["data:/data"]
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/note')"]
      interval: 1s
      retries: 30
volumes:
  data: {{}}
"""


@pytest.mark.asyncio
async def test_a_two_service_task_reaches_its_peer_by_name_and_is_scored(shared: Path, tmp_path: Path) -> None:
    task = _task(tmp_path, TWO_SERVICES.format(image=IMAGE))
    # The peer by name over the network, and what it wrote as uid 1000 through the shared volume.
    (task / "solution/solve.sh").write_text(
        '#!/bin/bash\npython -c "import urllib.request; '
        "open('/tmp/answer', 'w').write(urllib.request.urlopen('http://db:8000/note').read().decode())\"\n"
        "cat /data/note >> /tmp/answer\n"
    )
    (task / "tests/test.sh").write_text(
        "#!/bin/bash\nmkdir -p /logs/verifier\n"
        "if [ \"$(cat /tmp/answer | tr -d '\\n')\" = sharedshared ]; then echo 1 > /logs/verifier/reward.txt; "
        "else echo 0 > /logs/verifier/reward.txt; fi\n"
    )
    assert await _run(shared, task, tmp_path / "out") == {"reward": 1.0}


# The platform directly: egress, isolation, expiry, file operations under dropped capabilities


@pytest_asyncio.fixture
async def platform(shared: Path) -> AsyncIterator[tuple[Platform, str]]:
    label = uuid.uuid4().hex[:12]
    cfg = _config(shared)
    built = cfg.build_platform(clock=SystemClock(), caps=cfg.platform_capabilities())
    try:
        yield built, label
    finally:
        try:
            for state in await built.list({TEST_LABEL: label}):
                await built.delete(state.iid)
        finally:
            await built.aclose()
            filters = {"label": [f"{TEST_LABEL}={label}"]}
            left = _listed("containers", filters), _listed("networks", filters)
            _remove_labelled(filters)
            assert left == ([], []), "the backend left labelled containers or networks behind"


def _spec(label: str, *, external: str = "none", main: MainProcess | None = None, **fields: Any) -> InstanceSpec:
    return InstanceSpec(
        image=IMAGE,
        resources=Resources(cpu="0.5", memory="256Mi"),
        labels={TEST_LABEL: label},
        timeout_seconds=600,
        external=ExternalPolicy(mode=external),  # type: ignore[arg-type]
        main=main,
        **fields,
    )


def _proc(argv: tuple[str, ...], timeout_s: float = 30.0, uid: int = 0) -> ProcessSpec:
    return ProcessSpec(
        argv=argv, uid=uid, gid=uid, cwd="/", env={"PATH": "/usr/local/bin:/usr/bin:/bin"}, timeout_s=timeout_s
    )


async def _python(platform: Platform, handle: InstanceHandle, code: str) -> str:
    result = await platform.exec(handle, _proc(("python", "-c", code)))
    assert result.exit_code == 0, result.stderr.decode()
    return result.stdout.decode().strip()


CONNECT = """
import socket, sys
s = socket.socket(); s.settimeout(3)
try:
    s.connect((sys.argv[1], int(sys.argv[2]))); print("open")
except OSError:
    print("closed")
"""


async def _connects(platform: Platform, handle: InstanceHandle, host: str, port: int) -> bool:
    result = await platform.exec(handle, _proc(("python", "-c", CONNECT, host, str(port))))
    return result.stdout.decode().strip() == "open"


def _gateway_of(platform: Platform, handle: InstanceHandle) -> Any:
    return _python(
        platform,
        handle,
        "import socket, struct\n"
        "for line in open('/proc/net/route').readlines()[1:]:\n"
        "    f = line.split()\n"
        "    if f[1] == '00000000': print(socket.inet_ntoa(struct.pack('<L', int(f[2], 16))))",
    )


@pytest.fixture
def listener() -> Iterator[int]:
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", 0))
    server.listen(16)
    yield server.getsockname()[1]
    server.close()


@pytest.mark.asyncio
async def test_egress_any_reaches_the_host_none_does_not_and_set_egress_switches(
    platform: tuple[Platform, str], listener: int
) -> None:
    p, label = platform
    out = await p.create(_spec(label, external="any"))
    closed = await p.create(_spec(label, external="none"))
    await p.connect({"out": out}, Topology())
    await p.connect({"closed": closed}, Topology())
    gateway = await _gateway_of(p, out)
    assert gateway
    assert await _connects(p, out, gateway, listener)
    assert await _gateway_of(p, closed) == ""
    assert not await _connects(p, closed, gateway, listener)

    await p.set_egress(out, ExternalPolicy(mode="none"))
    assert not await _connects(p, out, gateway, listener)
    await p.set_egress(closed, ExternalPolicy(mode="any"))
    assert await _connects(p, closed, await _gateway_of(p, closed), listener)
    with pytest.raises(FlotillaError, match="allowlist"):
        await p.set_egress(out, ExternalPolicy.allowlist(["example.com"]))


SERVE = MainProcess(
    argv=("python", "-m", "http.server", "8000"), uid=0, gid=0, cwd="/", env={"PATH": "/usr/local/bin:/usr/bin:/bin"}
)


async def _addresses(iid: str) -> list[str]:
    with _daemon() as client:
        networks = client.get(f"/containers/{iid}/json").json()["NetworkSettings"]["Networks"]
    return [n["IPAddress"] for n in networks.values() if n.get("IPAddress")]


@pytest.mark.asyncio
async def test_environments_and_networks_are_isolated_from_each_other(platform: tuple[Platform, str]) -> None:
    p, label = platform
    a_main = await p.create(_spec(label, external="any"))
    a_peer = await p.create(_spec(label, external="any", main=SERVE))
    a_other = await p.create(_spec(label, external="any", main=SERVE))  # same environment, no shared network
    b_main = await p.create(_spec(label, external="any", main=SERVE))
    topology = Topology(
        networks={
            "front": LinkNetwork(
                members=frozenset({"main", "peer"}), names={"peer": frozenset({"peer"}), "api": frozenset({"peer"})}
            ),
            "back": LinkNetwork(members=frozenset({"other"}), names={"other": frozenset({"other"})}),
        },
        extra_hosts={"main": {"static.example": "10.1.2.3"}},
    )
    await p.connect({"main": a_main, "peer": a_peer, "other": a_other}, topology)
    await p.connect(
        {"main": b_main},
        Topology(networks={"default": LinkNetwork(members=frozenset({"main"}), names={"main": frozenset({"main"})})}),
    )
    for handle in (a_peer, a_other, b_main):
        await p.start(handle)
    await asyncio.sleep(2)

    assert await _connects(p, a_main, "peer", 8000)
    assert await _connects(p, a_main, "api", 8000)
    assert await _python(p, a_main, "import socket; print(socket.gethostbyname('static.example'))") == "10.1.2.3"
    resolves_other = await p.exec(a_main, _proc(("python", "-c", "import socket; socket.gethostbyname('other')")))
    assert resolves_other.exit_code != 0
    for address in await _addresses(a_other.iid) + await _addresses(b_main.iid):
        assert not await _connects(p, a_main, address, 8000), address
    for address in await _addresses(a_peer.iid):
        assert not await _connects(p, b_main, address, 8000), address
    # Leaving and joining the egress network keeps the extra hosts.
    await p.set_egress(a_main, ExternalPolicy(mode="none"))
    await p.set_egress(a_main, ExternalPolicy(mode="any"))
    assert await _python(p, a_main, "import socket; print(socket.gethostbyname('static.example'))") == "10.1.2.3"


@pytest.mark.asyncio
async def test_an_expired_container_removes_itself_and_renew_extends_it(platform: tuple[Platform, str]) -> None:
    p, label = platform
    renewed = await p.create(replace(_spec(label), timeout_seconds=5))
    await p.renew(renewed.iid, SystemClock().now() + timedelta(seconds=600))
    expiring = await p.create(replace(_spec(label), timeout_seconds=2))
    for _ in range(100):
        try:
            await p.get(expiring.iid)
        except FlotillaError as exc:
            assert exc.category == "not_found"
            break
        await asyncio.sleep(0.2)
    else:
        pytest.fail("an expired container is still there")
    assert (await p.get(renewed.iid)).status == "running"


@pytest.mark.asyncio
async def test_files_and_stops_work_with_the_capabilities_they_need_and_the_workload_keeps_only_its_own(
    platform: tuple[Platform, str], tmp_path: Path
) -> None:
    p, label = platform
    # Admission refuses a task whose file operations lose a needed capability; with them kept, files work.
    security = SecurityOptions(cap_drop=frozenset({"ALL"}), cap_add=frozenset({"CHOWN", "DAC_OVERRIDE", "FOWNER"}))
    handle = await p.create(_spec(label, security=security))
    root = p.files(handle)
    await root.mkdir("work/private", mode=0o700, uid=1000, gid=1000)
    await root.write("work/private/secret.txt", b"only mine", mode=0o600, uid=1000, gid=1000)
    stat = await root.stat("work/private/secret.txt")
    assert stat is not None and (stat.mode, stat.uid, stat.gid, stat.size) == (0o600, 1000, 1000, 9)
    assert await root.list("work/private") == ["secret.txt"]
    assert await root.get_tree("work", tmp_path / "fetched") == []
    assert (tmp_path / "fetched/private/secret.txt").read_bytes() == b"only mine"
    assert (await p.exec(handle, _proc(("cat", "/work/private/secret.txt")))).exit_code == 0
    # A workload keeps only the capabilities the task gave it: MKNOD is not one, so no device nodes.
    denied = await p.exec(handle, _proc(("/.flotilla/bin/busybox", "mknod", "/work/node", "b", "7", "0")))
    assert denied.exit_code != 0
    if os.geteuid() == 0:  # signalled as the command's own identity; only a root test process owns its processes
        started = await p.spawn(handle, _proc(("sh", "-c", "sleep 300 & sleep 300"), timeout_s=30.0))
        await p.stop_process(handle, started, timeout=10.0)
        remaining = await p.exec(handle, _proc(("/.flotilla/bin/busybox", "pgrep", "sleep")))
        assert remaining.exit_code == 1
    await root.remove("work")
    assert await root.stat("work") is None


@pytest.mark.asyncio
async def test_the_work_storage_runs_file_operations_in_storage_sandboxes(
    platform: tuple[Platform, str], shared: Path, tmp_path: Path
) -> None:
    p, label = platform
    storage = _config(shared).work_storage(p, SystemClock(), labels={TEST_LABEL: label})
    seed = tmp_path / "seed"
    (seed / "d").mkdir(parents=True)
    (seed / "d/f").write_text("seeded")
    await storage.files.put_tree(seed, "launches/l1/v", uid=1000, gid=1000)
    seeded = shared / "launches/l1/v/d/f"
    assert seeded.read_text() == "seeded" and (seeded.stat().st_uid, seeded.stat().st_gid) == (1000, 1000)
    assert await storage.files.list("launches/l1/v") == ["d"]
    await storage.files.remove("launches/l1")
    assert not (shared / "launches/l1").exists()
