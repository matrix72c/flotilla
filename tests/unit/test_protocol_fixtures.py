from __future__ import annotations

import asyncio
import json
import runpy
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from flotilla.config import PlatformConfig
from flotilla.flow.harness import ActorService, HarnessCapabilities
from flotilla.models.platform import ExecResult, InstanceHandle
from flotilla.models.task import ActorSpec
from flotilla.runtime.client import Fleet
from flotilla.testing.harness import ScriptedHarness, Sleep, Write
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree
from flotilla.testing.protocol_task import INSPECT, LEDGER, PICK, write_warehouse_task
from flotilla.testing.runtime import deployment as runtime_deployment
from flotilla.testing.runtime import task
from flotilla.testing.task import TaskHarness
from flotilla.verifier import Infra, Result

deployment = runtime_deployment
type DeploymentFixture = tuple[PlatformConfig, FakePlatform, SharedTree]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shared", "separate"])
@pytest.mark.parametrize("tea,packed", [(2, 1), (1, 0)])
async def test_warehouse_scripts_grade_the_collected_order(tmp_path: Path, mode: str, tea: int, packed: int) -> None:
    scripts = write_warehouse_task(tmp_path / "task", mode=mode) / "tests"
    picker, inspector, warehouse, main = (AsyncMock() for _ in range(4))
    ctx = Mock(environment_mode=mode, result=Result)
    ctx.service.side_effect = {"warehouse": warehouse}.__getitem__
    ctx.actor.side_effect = {"picker": picker, "inspector": inspector}.__getitem__
    ctx.artifact.side_effect = tmp_path.joinpath
    await runpy.run_path(str(scripts / "setup.py"))["setup"](ctx)
    path, data = warehouse.write_file.await_args.args
    assert path == LEDGER
    ledger = json.loads(data)
    pick = {"order": "O-73", "box": "B-19"}
    inspect = {**pick, "release": "R-8"}
    ledger["boxes"].append({"order": "O-73", "id": "B-19", "items": {"tea": tea, "cup": 1}})
    ledger["releases"].append({**pick, "id": "R-8", "by": "inspector"})
    snapshot = json.dumps(ledger).encode()

    picker.save.side_effect = lambda src, name: (tmp_path / name).write_text(json.dumps({PICK: pick}[src]))
    inspector.save.side_effect = lambda src, name: (tmp_path / name).write_text(json.dumps({INSPECT: inspect}[src]))

    def collect_ledger(src: str, name: str) -> None:
        assert src == LEDGER
        for desk in (picker, inspector):
            if mode == "separate":
                desk.stop.assert_awaited_once_with()
            else:
                desk.stop.assert_not_awaited()
        (tmp_path / name).write_bytes(snapshot)

    warehouse.save.side_effect = collect_ledger
    await runpy.run_path(str(scripts / "collect.py"))["collect"](ctx)
    assert json.loads((tmp_path / "pick.json").read_bytes()) == pick
    assert json.loads((tmp_path / "inspect.json").read_bytes()) == inspect
    assert (tmp_path / "ledger.json").read_bytes() == snapshot

    if mode == "separate":
        ctx.service.side_effect = {"main": main}.__getitem__

    def audit(argv: list[str], *, timeout: int) -> ExecResult:
        assert argv == ["warehouse-cli", "audit", "--ledger", LEDGER]
        if mode == "shared":
            return ExecResult(0, snapshot, b"")
        main.write_file.assert_awaited_once_with(LEDGER, snapshot)
        return ExecResult(0, main.write_file.await_args.args[1], b"")

    (warehouse if mode == "shared" else main).run.side_effect = audit
    result = await runpy.run_path(str(scripts / "verify.py"))["verify"](ctx)
    assert result.rewards == {"packed": packed, "released": 1, "reward": packed}
    assert result.evidence == {"dispatch": "O-73", "box": "B-19", "release": "R-8"}


@pytest.mark.asyncio
async def test_wrong_receipt_shape_only_fails_its_own_condition(tmp_path: Path) -> None:
    verify = runpy.run_path(str(write_warehouse_task(tmp_path / "task") / "tests/verify.py"))["verify"]
    ctx = Mock(environment_mode="shared", result=Result)
    ctx.artifact.side_effect = tmp_path.joinpath
    (tmp_path / "pick.json").write_text('["not a packing receipt"]')
    (tmp_path / "inspect.json").write_text('{"order":"A","box":"B","release":"R"}')
    facts = {
        "dispatch": "A",
        "boxes": [{"id": "B", "order": "A"}],
        "releases": [{"order": "A", "box": "B", "id": "R", "by": "inspector"}],
    }
    ctx.service.return_value.run = AsyncMock(return_value=ExecResult(0, json.dumps(facts).encode(), b""))
    assert (await verify(ctx)).rewards == {"packed": 0, "released": 1, "reward": 0}


@pytest.mark.asyncio
async def test_warehouse_cannot_score_an_unreadable_ledger(tmp_path: Path) -> None:
    task_dir = write_warehouse_task(tmp_path / "task")
    verify = runpy.run_path(str(task_dir / "tests/verify.py"))["verify"]
    ctx = Mock(environment_mode="shared")
    ctx.artifact.return_value = None
    with pytest.raises(Infra, match="ledger missing"):
        await verify(ctx)
    ctx.service.assert_not_called()
    ctx.artifact.side_effect = {"ledger.json": tmp_path / "ledger.json"}.get
    ctx.service.return_value.run = AsyncMock(return_value=ExecResult(1, b"", b"invalid ledger"))
    with pytest.raises(Infra, match=r"^ledger audit failed: invalid ledger$"):
        await verify(ctx)
    ctx.service.return_value.run.return_value = ExecResult(0, b"", b"", timed_out=True)
    with pytest.raises(Infra, match="ledger audit timed out"):
        await verify(ctx)
    ctx.result.assert_not_called()


@pytest.mark.asyncio
async def test_unit_files_and_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: DeploymentFixture
) -> None:
    cfg, platform, _ = deployment
    TaskHarness(platform, monkeypatch)
    async with Fleet(config=cfg) as fleet:
        handle = await fleet.open(task())
        service = handle.service("main")
        await service.write_file("/etc/passwd", b"picker:x:1001:202::/:/bin/sh\n")
        assert await service.identity("picker") == (1001, 202)
        source = tmp_path / "source"
        (source / "empty").mkdir(parents=True)
        (source / "SKILL.md").write_bytes(b"pack")
        await service.upload_dir(source, "/skills/packing")
        for path, kind in (("empty", "dir"), ("SKILL.md", "file"), ("missing", None)):
            found = await service.stat(f"/skills/packing/{path}")
            assert (found and found.kind) == kind
        assert await service.read_file("/skills/packing/SKILL.md") == b"pack"
        await service.download_dir("/skills/packing", tmp_path / "saved")
        assert (tmp_path / "saved/empty").is_dir()
        assert (tmp_path / "saved/SKILL.md").read_bytes() == b"pack"
        await handle.release()


@pytest.mark.asyncio
async def test_upload_dir_as_root_is_readable_by_every_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: DeploymentFixture
) -> None:
    """A tree placed as root keeps its bits with `a+rX` added; one placed as the service keeps them as they are."""
    cfg, platform, _ = deployment
    TaskHarness(platform, monkeypatch)
    written: list[tuple[str, int, int, int]] = []
    original = platform.write_file

    async def write(handle: InstanceHandle, path: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        written.append((path, mode, uid, gid))
        await original(handle, path, data, mode=mode, uid=uid, gid=gid)

    monkeypatch.setattr(platform, "write_file", write)
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_bytes(b"pack")
    (source / "SKILL.md").chmod(0o600)
    async with Fleet(config=cfg) as fleet:
        handle = await fleet.open(task())
        service = handle.service("main")
        written.clear()
        await service.upload_dir(source, "/skills/packing")
        await service.upload_dir(source, "/skills/root", uid=0, gid=0)
        assert [entry[:2] for entry in written] == [
            ("/skills/packing/SKILL.md", 0o600),
            ("/skills/root/SKILL.md", 0o644),
        ]
        assert written[1][2:] == (0, 0)
        await handle.release()


@pytest.mark.asyncio
async def test_cancelled_scripted_harness_stops_its_process(tmp_path: Path, deployment: DeploymentFixture) -> None:
    """The flow enforces the Actor's limit by cancelling the harness; the scripted harness then stops its process."""
    cfg, platform, _ = deployment
    clock = ManualClock()
    harness = ScriptedHarness(
        {"main": [Sleep(10), Write("/late", b"late")]}, platform, clock=clock, capabilities=HarnessCapabilities()
    )
    actor = ActorSpec("main", "main", "Pack.", 3, "1001:1002")
    async with Fleet(config=cfg) as fleet:
        handle = await fleet.open(task())
        service = ActorService(handle.service("main"))
        iid = (await handle.info()).services[0].instance_id
        running = asyncio.create_task(harness.run(actor, service, tmp_path / "actor"))
        while ("spawn", iid) not in platform.log:
            await asyncio.sleep(0.001)
        await clock.advance(3)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert harness.received == [actor]
        assert platform.file(iid, "/late") is None
        await handle.release()
        assert (
            platform.log.index(("spawn", iid))
            < platform.log.index(("status", iid))
            < platform.log.index(("delete", iid))
        )
