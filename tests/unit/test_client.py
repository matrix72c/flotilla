"""The public client: a deployment's configuration, planning that creates nothing, and runs planned the same way."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from flotilla import Flotilla, Plan, PlatformConfig, Refused, RunConfig
from flotilla.flow.harness import HarnessCapabilities
from flotilla.runtime.client import Fleet
from flotilla.testing.config import toml_file
from flotilla.testing.harness import ScriptedHarness
from flotilla.testing.planning import FakeConfigs
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree

IMAGE = "example.invalid/unit@sha256:" + "c" * 64


def build_task(base: Path) -> Path:
    """One task directory, shaped the way flotilla reads one, graded in a separate verifier environment."""
    task = base / "dataset" / "ds" / "task-a"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "tests/test.sh").write_text("#!/bin/sh\nexit 0\n")
    (task / "instruction.md").write_text("Solve the task.\n")
    config = (
        f'[environment]\ndocker_image = "{IMAGE}"\ncpus = 1\nmemory_mb = 128\n'
        'build_timeout_sec = 90\nnetwork_mode = "no-network"\n'
    )
    config += f'[verifier]\nenvironment_mode = "separate"\n[verifier.environment]\ndocker_image = "{IMAGE}"\n'
    (task / "task.toml").write_text(config)
    return task


def write_deployment(base: Path) -> Path:
    """A spec a consumer constructed, written where `PlatformConfig.from_toml` can load it."""
    base.mkdir(parents=True, exist_ok=True)
    spec: dict[str, Any] = {
        "opensandbox": {
            "endpoint": "http://fixture.test",
            "credential_env": "TEST_CREDENTIAL",
            "network": {"link": "sandbox"},
        },
        "storage": {"host_path": "/srv/shared", "sandbox": {"image": "fixture/storage:1"}},
    }
    return toml_file(PlatformConfig.from_mapping(spec), base / "platform.toml")


PLANNING = RunConfig(run_id="plan", output_dir=Path("unused"))


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Planning reads each image's config and nothing else remote; any reach for the platform is a failure."""
    monkeypatch.setattr(PlatformConfig, "image_configs", lambda self: FakeConfigs())

    def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("planning reached the platform")

    monkeypatch.setattr(PlatformConfig, "build_platform", unreachable)


@pytest.fixture
def published(tmp_path: Path) -> tuple[Path, Path]:
    return write_deployment(tmp_path / "data"), build_task(tmp_path / "data")


def test_credentials_bind_only_the_platform_variable(
    tmp_path: Path, published: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = PlatformConfig.from_toml(published[0])
    monkeypatch.delenv("TEST_CREDENTIAL", raising=False)
    monkeypatch.delenv("CONSUMER_KEY", raising=False)
    secrets = tmp_path / "private.env"
    secrets.write_text("TEST_CREDENTIAL=ak:sk\nCONSUMER_KEY=other\n")
    config.bind_credentials(secrets)
    assert os.environ["TEST_CREDENTIAL"] == "ak:sk"
    assert "CONSUMER_KEY" not in os.environ
    monkeypatch.setenv("TEST_CREDENTIAL", "different")
    with pytest.raises(ValueError, match="conflicts"):
        config.bind_credentials(secrets)
    secrets.write_text("CONSUMER_KEY=other\n")
    monkeypatch.delenv("TEST_CREDENTIAL")
    with pytest.raises(ValueError, match="does not set TEST_CREDENTIAL"):
        config.bind_credentials(secrets)


@pytest.mark.asyncio
async def test_planning_needs_no_platform_and_a_client_that_only_planned_closes_clean(
    published: tuple[Path, Path],
) -> None:
    """A plan reads the task directory and image configs only, before the client has started or connected."""
    path, task = published
    async with Flotilla(PlatformConfig.from_toml(path)) as client:
        plan = client.plan(task, PLANNING)
        assert isinstance(plan, Plan)
        assert [sorted(group.services) for group in plan.groups] == [["main"], ["main"]]
        assert plan.run.build_timeout_sec == 90
        assert plan.run.services["main"].memory == "128Mi"
        with pytest.raises(Refused, match="task"):
            client.plan(task.parent / "absent", PLANNING)
        report = await client.close()
    assert report.clean and report.cleaned == 0


def test_planning_does_not_scan_unused_directories(
    published: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    path, task = published
    unused = task / "environment/unused"
    unused.mkdir()
    (unused / "data").write_text("unused")
    scandir = os.scandir

    def checked(directory: Path) -> Any:
        assert Path(directory) != unused
        return scandir(directory)

    monkeypatch.setattr(os, "scandir", checked)
    Flotilla(PlatformConfig.from_toml(path)).plan(task, PLANNING)


@pytest.mark.parametrize("binds", ["./parent/data:/data", "./parent/data:/data, ./parent/data:/shared"])
def test_planning_refuses_a_source_under_an_escaping_link(published: tuple[Path, Path], binds: str) -> None:
    path, task = published
    env = task / "environment"
    (task.parent / "data").mkdir()
    (env / "parent").symlink_to(task.parent, target_is_directory=True)
    (env / "docker-compose.yaml").write_text(f"services:\n  main:\n    volumes: [{binds}]\n")
    with pytest.raises(Refused, match="task directory"):
        Flotilla(PlatformConfig.from_toml(path)).plan(task, PLANNING)


@pytest.mark.asyncio
async def test_a_client_releases_its_image_configs_on_close(
    published: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Tracked(FakeConfigs):
        closed = 0

        def close(self) -> None:
            self.closed += 1

    reader = Tracked()
    monkeypatch.setattr(PlatformConfig, "image_configs", lambda self: reader)
    client = Flotilla(PlatformConfig.from_toml(published[0]))
    client.plan(published[1], PLANNING)
    assert reader.reads
    await client.close()
    assert reader.closed == 1
    await client.close()  # closing again is harmless
    assert reader.closed == 1
    await Flotilla(PlatformConfig.from_toml(published[0])).close()  # so is closing one that never planned


def test_planning_with_harnesses_checks_the_binding(published: tuple[Path, Path]) -> None:
    """Empty harnesses skip the binding; given ones must bind each Actor exactly once."""
    client = Flotilla(PlatformConfig.from_toml(published[0]))
    harness = ScriptedHarness(
        {}, FakePlatform(client._config.platform_capabilities()), capabilities=HarnessCapabilities()
    )
    client.plan(published[1], RunConfig("r", Path("out"), {"main": harness}))
    with pytest.raises(Refused, match="bind each Actor once") as refused:
        client.plan(published[1], RunConfig("r", Path("out"), {"main": harness, "other": harness}))
    assert refused.value.origin == "flow"


@pytest.mark.asyncio
async def test_a_run_refuses_an_unbound_actor_before_anything_is_created(
    tmp_path: Path, published: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = AsyncMock()
    monkeypatch.setattr(Fleet, "open", opened)
    async with Flotilla(PlatformConfig.from_toml(published[0])) as client:
        with pytest.raises(Refused, match="bind each Actor once") as refused:
            await client.run(published[1], RunConfig("r", tmp_path / "out"))
    assert refused.value.origin == "flow"
    assert not opened.called and not (tmp_path / "out").exists()


@pytest.mark.asyncio
async def test_a_run_plans_with_the_clients_own_plan(
    tmp_path: Path, published: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run` takes the planning step `plan` is: the same call, with the same arguments."""
    calls: list[tuple[Path, RunConfig]] = []
    original = Flotilla.plan

    def recorded(self: Flotilla, task: Path, config: RunConfig) -> Plan:
        calls.append((task, config))
        return original(self, task, config)

    monkeypatch.setattr(Flotilla, "plan", recorded)
    config = RunConfig("r", tmp_path / "out")
    async with Flotilla(PlatformConfig.from_toml(published[0])) as client:
        with pytest.raises(Refused):
            await client.run(published[1], config)
    assert calls == [(published[1], config)]


@pytest.mark.asyncio
async def test_a_run_plans_off_the_event_loop(
    tmp_path: Path, published: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Task and image-config reads must not block the event loop shared by the client's runs."""
    gate, read_on, wait_s = threading.Event(), [], 2.0
    original = Flotilla.plan

    def slow(self: Flotilla, task: Path, config: RunConfig) -> Plan:
        read_on.append(threading.get_ident())
        gate.wait(wait_s)
        return original(self, task, config)

    monkeypatch.setattr(Flotilla, "plan", slow)
    config = RunConfig("r", tmp_path / "out")
    async with Flotilla(PlatformConfig.from_toml(published[0])) as client:
        started = time.monotonic()
        running = asyncio.ensure_future(client.run(published[1], config))
        while not read_on:
            await asyncio.sleep(0.001)
        held = time.monotonic() - started
        gate.set()
        with pytest.raises(Refused):
            await running
    assert held < wait_s / 2 and read_on[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_a_fleet_start_touches_no_storage_and_closes_with_an_empty_report(
    published: tuple[Path, Path],
    platform: FakePlatform,
    clock: ManualClock,
    tree: SharedTree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runtime keeps no sandbox of its own: starting reaches the platform for nothing, and closing removes
    nothing from shared storage: the launch directory is `flotilla gc`'s to collect."""
    monkeypatch.setattr("flotilla.platform.clock.SystemClock", lambda: clock)
    monkeypatch.setattr(PlatformConfig, "build_platform", lambda *_, **caps: platform)
    monkeypatch.setattr(platform, "aclose", AsyncMock(), raising=False)
    fleet = Fleet(config=PlatformConfig.from_toml(published[0]))
    await clock.run(fleet.start())
    assert not platform.calls["create"] and not platform.calls["list"]
    report = await clock.run(fleet.close())
    assert report.clean and report.cleaned == 0 and not report.remaining
    assert not platform.calls["delete"] and not any(key.startswith("launches") for key in tree.dirs | tree.files)
