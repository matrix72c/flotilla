from __future__ import annotations

import asyncio
import json
import runpy
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from flotilla import Flotilla
from flotilla.config import PlatformConfig
from flotilla.flow.harness import HarnessCapabilities
from flotilla.models.platform import ExecResult
from flotilla.models.task import ActorSpec
from flotilla.platform.sandbox_root import BUSYBOX
from flotilla.testing.harness import ScriptedHarness, Sleep, Write
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree
from flotilla.testing.protocol_task import write_warehouse_task
from flotilla.testing.runtime import deployment as runtime_deployment
from flotilla.testing.runtime import task
from flotilla.testing.task import TaskHarness
from flotilla.verifier import Infra, Result

deployment = runtime_deployment
type DeploymentFixture = tuple[PlatformConfig, FakePlatform, SharedTree]


@pytest.mark.asyncio
@pytest.mark.parametrize("tea,packed", [(2, 1), (1, 0)])
async def test_warehouse_scores_box_and_release_independently(tmp_path: Path, tea: int, packed: int) -> None:
    task_dir = write_warehouse_task(tmp_path / "task")
    verify = runpy.run_path(str(task_dir / "tests/verify.py"))["verify"]
    pick = {"order": "O-73", "box": "B-19"}
    inspect = {**pick, "release": "R-8"}
    ledger = {
        "dispatch": "O-73",
        "orders": {"O-73": {"tea": 2, "cup": 1}},
        "boxes": [{"order": "O-73", "id": "B-19", "items": {"tea": tea, "cup": 1}}],
        "releases": [{**pick, "id": "R-8", "by": "inspector"}],
    }
    for name, data in (("pick", pick), ("inspect", inspect), ("ledger", ledger)):
        (tmp_path / f"{name}.json").write_text(json.dumps(data))
    ctx = Mock(environment_mode="shared", result=Result)
    ctx.artifact.side_effect = tmp_path.joinpath
    ctx.service.return_value.run = AsyncMock(return_value=ExecResult(0, (tmp_path / "ledger.json").read_bytes(), b""))
    result = await verify(ctx)
    assert result.rewards == {"packed": packed, "released": 1, "reward": packed}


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
    ctx.result.assert_not_called()


@pytest.mark.asyncio
async def test_unit_files_and_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: DeploymentFixture
) -> None:
    cfg, platform, _ = deployment
    TaskHarness(platform, monkeypatch)
    async with Flotilla(config=cfg) as fleet:
        handle = await fleet.open(task())
        service = handle.service("main")
        await service.write_file("/etc/passwd", b"picker:x:1001:202::/:/bin/sh\n")
        for flag, number in (("-u", b"1001"), ("-g", b"202")):
            assert (await service.exec([BUSYBOX, "id", flag, "picker"])).stdout.strip() == number
        source = tmp_path / "source"
        (source / "empty").mkdir(parents=True)
        (source / "SKILL.md").write_bytes(b"pack")
        await service.upload_dir(source, "/skills/packing")
        for flag, path, rc in (("-d", "empty", 0), ("-d", "SKILL.md", 1), ("-e", "SKILL.md", 0), ("-e", "missing", 1)):
            assert (await service.exec([BUSYBOX, "test", flag, f"/skills/packing/{path}"])).exit_code == rc
        assert await service.read_file("/skills/packing/SKILL.md") == b"pack"
        await service.download_dir("/skills/packing", tmp_path / "saved")
        assert (tmp_path / "saved/empty").is_dir()
        assert (tmp_path / "saved/SKILL.md").read_bytes() == b"pack"
        await handle.release()


@pytest.mark.asyncio
async def test_scripted_timeout_stops_only_the_process(tmp_path: Path, deployment: DeploymentFixture) -> None:
    cfg, platform, _ = deployment
    clock = ManualClock()
    harness = ScriptedHarness(
        {"main": [Sleep(10), Write("/late", b"late")]}, platform, clock=clock, capabilities=HarnessCapabilities()
    )
    actor = ActorSpec("main", "main", "Pack.", 3, "1001:1002")
    async with Flotilla(config=cfg) as fleet:
        handle = await fleet.open(task())
        service = handle.service("main")
        iid = (await handle.info()).services[0].instance_id
        running = asyncio.create_task(harness.run(actor, service, tmp_path / "actor"))
        report = await clock.run(running)
        assert harness.received == [actor]
        assert report.reason == "timeout" and report.duration_sec == 3
        assert platform.file(iid, "/late") is None
        assert platform.file(iid, "/logs/agent/scripted.log") == b"timeout"
        assert (tmp_path / "actor/scripted.log").read_text() == "timeout"
        await handle.release()
        assert (
            platform.log.index(("start_process", iid))
            < platform.log.index(("process_status", iid))
            < platform.log.index(("delete", iid))
        )
