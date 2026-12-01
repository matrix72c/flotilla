"""Authentication rejection must not become an unbounded lifecycle retry."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager

import pytest

from flotilla import Flotilla
from flotilla.config import PlatformConfig
from flotilla.core.deletion import Deleter
from flotilla.core.storage_sandbox import StorageSandboxSettings, work_root
from flotilla.core.waiting import wait_running
from flotilla.platform.base import ErrorCategory, FlotillaError
from flotilla.platform.sandbox_root import SandboxRoot
from flotilla.testing.environments import FixtureRequest, open_fixture
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree
from flotilla.testing.runtime import deployment as deployment
from flotilla.testing.runtime import task

STORAGE = StorageSandboxSettings(image="storage@sha256:abc")


def denied() -> FlotillaError:
    return FlotillaError("HTTP 401", stage="create", category=ErrorCategory.INVALID, retryable=False)


async def _enter(cm: AbstractAsyncContextManager[SandboxRoot]) -> None:
    async with cm:
        pass


@pytest.mark.asyncio
async def test_rejected_cleanup_is_immediate_and_unconfirmed(platform: FakePlatform, clock: ManualClock) -> None:
    deleter = Deleter(platform, clock)
    platform.inject_fault("delete", denied())
    assert not await deleter.delete("owned")
    platform.inject_fault("list", denied())
    assert not await deleter.scope().sweep({"launch": "owned"}, until=30)
    assert clock.monotonic() == 0


@pytest.mark.asyncio
async def test_rejected_readiness_does_not_wait_for_startup_timeout(platform: FakePlatform, clock: ManualClock) -> None:
    platform.inject_fault("get", denied())
    with pytest.raises(FlotillaError) as error:
        await wait_running(platform, clock, "owned", stage="prepare")
    assert error.value.category is ErrorCategory.INVALID
    assert error.value.stage == "prepare"
    assert clock.monotonic() == 0


@pytest.mark.asyncio
async def test_storage_sandbox_with_rejected_readiness_is_released(platform: FakePlatform, clock: ManualClock) -> None:
    platform.inject_fault("get", denied())
    with pytest.raises(FlotillaError) as error:
        await clock.run(_enter(work_root(platform, clock, STORAGE)))
    assert error.value.category is ErrorCategory.INVALID and error.value.stage == "prepare"
    assert not platform.instances()
    assert clock.monotonic() == 0


@pytest.mark.asyncio
async def test_storage_sandbox_with_a_lost_create_response_is_left_to_the_ttl(
    platform: FakePlatform, clock: ManualClock
) -> None:
    platform.inject_create_then_fail(
        FlotillaError("response lost", stage="create", category=ErrorCategory.TRANSIENT, retryable=True)
    )
    with pytest.raises(FlotillaError, match="response lost"):
        await clock.run(_enter(work_root(platform, clock, STORAGE)))
    assert len(platform.instances()) == 1  # no handle to delete it by
    assert clock.monotonic() == 0


@pytest.mark.asyncio
async def test_public_rejected_create_is_not_retried_and_cleans_up(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
) -> None:
    """A rejected create is the platform's answer, not an unknown outcome: it surfaces once, is not reconciled as a
    success, and the close has nothing of this launch left to delete."""
    cfg, platform, _ = deployment
    platform.inject_fault("create", denied())
    async with Flotilla(config=cfg) as fleet:
        with pytest.raises(FlotillaError, match="HTTP 401"):
            await open_fixture(fleet, FixtureRequest(task(), "process"))
    assert fleet.cleanup_report is not None and fleet.cleanup_report.clean
    assert platform.calls["create"] == 1 and not platform.instances()
