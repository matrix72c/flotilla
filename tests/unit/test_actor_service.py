"""The service handle a harness gets: directory creation with an owner, and processes with redirected streams."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from flotilla.config import PlatformConfig
from flotilla.flow.harness import ActorService
from flotilla.models.platform import InstanceHandle, ProcessSpec
from flotilla.platform.opensandbox.execd import BUSYBOX, command_body
from flotilla.platform.toolkit import wrap_argv
from flotilla.runtime.client import Fleet
from flotilla.testing.environments import FixtureRequest, environment
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as deployment
from flotilla.testing.runtime import task

SHIPPED = Path(__file__).resolve().parents[2] / "src/flotilla/share/bin/busybox"


@pytest.mark.asyncio
async def test_mkdir_creates_as_the_given_identity_or_the_services_own(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, platform, _ = deployment
    made: list[tuple[str, int, int, int]] = []
    original = platform.make_dir

    async def recorded(handle: InstanceHandle, path: str, *, mode: int, uid: int, gid: int) -> None:
        made.append((path, mode, uid, gid))
        await original(handle, path, mode=mode, uid=uid, gid=gid)

    monkeypatch.setattr(platform, "make_dir", recorded)
    async with Fleet(config=cfg) as fleet, environment(fleet, FixtureRequest(task(), "mkdir")) as env:
        service = ActorService(env.agent)
        await service.mkdir("/tmp/home/.claude", uid=1000, gid=1001)
        await service.mkdir("/tmp/plain", mode=0o700)
        assert (await service.stat("/tmp/home/.claude")) is not None
        with pytest.raises(ValueError, match="absolute"):
            await service.mkdir("relative")
    assert made == [("/tmp/home/.claude", 0o755, 1000, 1001), ("/tmp/plain", 0o700, 0, 0)]


@pytest.mark.asyncio
async def test_write_file_defaults_each_owner_field_to_the_service_identity(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, platform, _ = deployment
    written: list[tuple[int, int, int]] = []
    original = platform.write_file

    async def recorded(handle: InstanceHandle, path: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        written.append((mode, uid, gid))
        await original(handle, path, data, mode=mode, uid=uid, gid=gid)

    async with Fleet(config=cfg) as fleet, environment(fleet, FixtureRequest(task(), "write")) as env:
        monkeypatch.setattr(platform, "write_file", recorded)
        service = ActorService(env.agent)
        await service.write_file("/tmp/private", b"config", mode=0o600, uid=1000, gid=1001)
        await service.write_file("/tmp/user", b"", uid=1000)
        await service.write_file("/tmp/group", b"", gid=1001)
        await service.write_file("/tmp/plain", b"")
        assert written == [(0o600, 1000, 1001), (0o644, 1000, 0), (0o644, 0, 1001), (0o644, 0, 0)]


@pytest.mark.asyncio
async def test_a_process_reads_and_writes_the_files_it_is_given(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
) -> None:
    """The streams reach the backend as paths; output files exist once the process starts, and a missing
    input ends the process before it runs."""
    cfg, platform, _ = deployment
    async with Fleet(config=cfg) as fleet, environment(fleet, FixtureRequest(task(), "streams")) as env:
        service = ActorService(env.agent)
        await service.write_file("/tmp/in.md", b"the instruction")
        process = await service.start_process(
            ["agent"], uid=1000, gid=1000, stdin="/tmp/in.md", stdout="/tmp/out/stdout.json", stderr="/tmp/err.txt"
        )
        iid = next(i for i in platform.iids() if platform.pids(i))
        spec = platform.process_spec(iid, process.id)
        assert (spec.stdin, spec.stdout, spec.stderr) == ("/tmp/in.md", "/tmp/out/stdout.json", "/tmp/err.txt")
        assert (await process.status()).running
        assert await service.read_file("/tmp/out/stdout.json") == b""
        assert await service.read_file("/tmp/err.txt") == b""

        missing = await service.start_process(["agent"], stdin="/tmp/absent", stdout="/tmp/never")
        status = await missing.status()
        assert not status.running and status.exit_code == 1 and "absent" in str(status.error)
        assert platform.file(iid, "/tmp/never") is None
        assert service._processes == [process, missing]  # the flow stops these at the Actor's limit
        with pytest.raises(ValueError, match="absolute"):
            await service.start_process(["agent"], stdout="out.txt")
        await process.stop()


def test_the_backend_redirects_in_the_outermost_shell() -> None:
    proc = ProcessSpec(("claude", "-p"), 1000, 1000, "/", {"HOME": "/h"}, None, "/tmp/in", "/tmp/o u t", None)
    argv = command_body(proc, background=True)["argv"]
    assert argv == wrap_argv(proc.argv, ["HOME"], " </tmp/in >'/tmp/o u t'")
    assert argv[3].endswith("\"$@\" </tmp/in >'/tmp/o u t'")


@pytest.mark.parametrize("home", [True, False])
def test_redirected_streams_pass_through_every_exec(tmp_path: Path, home: bool) -> None:
    """Run the wrapper the backend sends with the BusyBox it ships: what reaches the argv is the files."""
    if not SHIPPED.is_file():
        pytest.skip("the BusyBox binary is not in this checkout")
    (tmp_path / "in").write_text("from stdin\n")
    env = {"X": "1", **({"HOME": "/"} if home else {})}
    proc = ProcessSpec(
        ("sh", "-c", 'cat; echo "$X" err >&2'),
        0,
        0,
        "/",
        env,
        None,
        str(tmp_path / "in"),
        str(tmp_path / "o u t"),
        str(tmp_path / "err"),
    )
    argv: list[Any] = [part.replace(BUSYBOX, str(SHIPPED)) for part in command_body(proc, background=True)["argv"]]
    result = subprocess.run(argv, env=env, capture_output=True, check=False)
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    assert (tmp_path / "o u t").read_text() == "from stdin\n"
    assert (tmp_path / "err").read_text() == "1 err\n"
