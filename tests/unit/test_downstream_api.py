"""Public planning with a run's own default resources, and confirmed background process control."""

import asyncio
import pathlib

import pytest

from flotilla import EnvironmentResources
from flotilla.config import PlatformConfig
from flotilla.platform.base import ExecOutcomeUnknown, Resources
from flotilla.runtime.client import Fleet
from flotilla.testing.environments import FixtureRequest, open_fixture
from flotilla.testing.planning import APP, FakeConfigs, _task, planned_environment
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as deployment
from flotilla.testing.runtime import task


def test_planning_sizes_a_service_from_the_callers_default(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    tmp_path: pathlib.Path,
) -> None:
    """A service whose task declares nothing gets the caller's default size; a declared one keeps its own."""
    path = _task(tmp_path, "task", compose=f"services:\n  main:\n    image: {APP}\n")
    planned = planned_environment(path, configs=FakeConfigs(), resources=EnvironmentResources(cpus=3, memory_mb=1024))
    assert planned.units["main"].resources == Resources(cpu="3", memory="1024Mi")
    declared = _task(tmp_path, "sized", compose=f"services:\n  main:\n    image: {APP}\n    cpus: 8\n")
    kept = planned_environment(declared, configs=FakeConfigs(), resources=EnvironmentResources(cpus=3))
    assert kept.units["main"].resources.cpu == "8"


@pytest.mark.asyncio
async def test_wait_timeout_is_not_a_stop_and_stop_confirms_exit(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
) -> None:
    cfg, platform, _ = deployment
    async with Fleet(config=cfg) as fleet:
        env = await open_fixture(fleet, FixtureRequest(task(), "process"))
        process = await env.agent.start_process(["sleep", "30"])
        with pytest.raises(TimeoutError):
            await process.wait(timeout=0.01, poll_interval=0.001)
        assert (await process.status()).running
        await process.stop()
        status = await process.wait(timeout=1)
        assert status.found and not status.running
        await env.check()
        await env.release()
    assert not await platform.list({})


@pytest.mark.asyncio
async def test_waiter_cancellation_preserves_process_ownership(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
) -> None:
    cfg, platform, _ = deployment
    async with Fleet(config=cfg) as fleet:
        env = await open_fixture(fleet, FixtureRequest(task(), "cancel-wait"))
        process = await env.agent.start_process(["sleep", "30"])
        waiting = asyncio.create_task(process.wait())
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert (await process.status()).running
        await env.release()
    assert not await platform.list({})


@pytest.mark.asyncio
async def test_stop_of_exited_process_confirms_without_side_effects(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
) -> None:
    cfg, platform, _ = deployment
    async with Fleet(config=cfg) as fleet:
        env = await open_fixture(fleet, FixtureRequest(task(), "process"))
        process = await env.agent.start_process(["sleep", "30"])
        iid = next(i for i in platform.iids() if platform.pids(i))
        platform.finish_process(iid, platform.pids(iid)[0], 0)  # The agent exited on its own.
        await process.stop()
        assert (await process.status()).exit_code == 0
        await env.check()
        assert (await env.agent.exec(["true"])).exit_code == 0
        await env.release()
    assert not await platform.list({})


@pytest.mark.asyncio
async def test_stop_after_record_loss_raises_and_releases_the_environment(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
) -> None:
    cfg, platform, _ = deployment
    async with Fleet(config=cfg) as fleet:
        env = await open_fixture(fleet, FixtureRequest(task(), "process"))
        process = await env.agent.start_process(["sleep", "30"])
        iid = next(i for i in platform.iids() if platform.pids(i))
        platform.lose_processes(iid)  # The exec daemon lost its records.
        with pytest.raises(ExecOutcomeUnknown):
            await process.stop()
    assert not await platform.list({})
