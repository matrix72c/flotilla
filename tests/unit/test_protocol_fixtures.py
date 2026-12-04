from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from flotilla import Flotilla
from flotilla.config import PlatformConfig
from flotilla.flow.harness import HarnessCapabilities
from flotilla.models.task import ActorSpec
from flotilla.platform.sandbox_root import BUSYBOX
from flotilla.testing.harness import ScriptedHarness, Sleep, Write
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree
from flotilla.testing.runtime import deployment as runtime_deployment
from flotilla.testing.runtime import task
from flotilla.testing.task import TaskHarness

deployment = runtime_deployment
type DeploymentFixture = tuple[PlatformConfig, FakePlatform, SharedTree]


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
