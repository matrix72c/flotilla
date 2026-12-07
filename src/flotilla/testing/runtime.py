"""The real client and runtime on a fake platform and a fake registry, with cancellation and resource ownership."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from flotilla.config import PlatformConfig
from flotilla.models.plan import ExecContext, TrialPlan, Unit
from flotilla.platform.base import ExecResult, ProcessSpec, Resources
from flotilla.platform.clock import SystemClock
from flotilla.runtime.client import Fleet
from flotilla.runtime.manager import Manager
from flotilla.runtime.types import CleanupReport
from flotilla.testing.config import config_data
from flotilla.testing.planning import FakeConfigs
from flotilla.testing.platform import FakePlatform, SharedTree


@pytest.fixture
def deployment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[PlatformConfig, FakePlatform, SharedTree]:
    data = config_data(
        runtime={"close_timeout_s": 1},
        platform={"list_visibility_s": 0.01, "link_max_members": 10},
    )
    cfg = PlatformConfig.from_mapping(data)
    clock = SystemClock()
    platform = FakePlatform(
        cfg.platform_capabilities(), clock=clock, declared_ownership=cfg.opensandbox_settings().volume_ownership
    )
    platform.initial_files["/etc/hosts"] = b"127.0.0.1 localhost\n"

    def execute(iid: str, proc: ProcessSpec) -> ExecResult:
        return ExecResult(0, json.dumps({"argv": proc.argv, "env": dict(proc.env)}).encode(), b"")

    # Commands on shared storage -- a storage sandbox's, and a unit's on a mounted volume -- act on the tree;
    # anything else a unit runs answers with its own argv and environment.
    platform.set_exec_handler(execute)
    tree = SharedTree(platform)
    tree.dirs.add("")
    # Each declared read-only input root must exist before the client starts.
    tree.dirs.update(SharedTree.input_key(name) for name in cfg.inputs)

    def manager(config: PlatformConfig) -> Manager:
        return Manager(config, platform=platform, clock=clock)

    monkeypatch.setattr("flotilla.runtime.client.Manager", manager)
    # A client plans with a fake registry, so a whole run needs no network.
    monkeypatch.setattr(PlatformConfig, "image_configs", lambda self: FakeConfigs())
    return cfg, platform, tree


def task() -> TrialPlan:
    return TrialPlan(
        task="test",
        task_dir=Path("/task"),
        agent_service="main",
        units={
            "main": Unit(
                image="image@sha256:" + "b" * 64,
                resources=Resources(cpu="1", memory="512Mi"),
                context=ExecContext(env={"PATH": "/bin"}, uid=0, gid=0, cwd="/"),
                command=None,
            )
        },
    )


async def set_cleanup_retry_window(client: Fleet, seconds: float) -> None:
    """Bound fake-backend deletion retries in downstream fault-injection tests."""

    async def configure(manager: Manager) -> None:
        manager.deleter.retry_deadline_s = seconds

    await client._call(configure)


async def retry_cleanup(client: Fleet, report: CleanupReport, timeout: float = 2) -> None:
    """Retry fake launch residuals after a test removes its deletion fault."""
    for residual in report.remaining:
        await client._release_environment(residual.environment_id, timeout)
