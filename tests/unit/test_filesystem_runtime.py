"""Public open and file transfers with a read-only root and framework scratch mount."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from flotilla.config import PlatformConfig
from flotilla.platform.base import (
    FlotillaError,
    InstanceHandle,
    Resources,
    SharedVolume,
    TmpfsMount,
)
from flotilla.platform.fileroot import FileRoot
from flotilla.platform.opensandbox.filesystem import INTERNAL_LIMITS
from flotilla.runtime.client import Fleet
from flotilla.runtime.manager import Manager
from flotilla.runtime.types import OpenOptions, RunRequest
from flotilla.testing.environments import FixtureRequest, environment
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as deployment
from flotilla.testing.runtime import task


@pytest.mark.asyncio
async def test_external_mount_passthrough_and_cleanup_boundary(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
) -> None:
    cfg, platform, tree = deployment
    key = "external/data"
    tree.dirs.add(key)
    tree.owners[key] = "123:456"
    tree.modes[key] = "0750"
    mount = SharedVolume(key, "/external", True)
    async with Fleet(config=cfg) as fleet:
        async with fleet.environment(task(), OpenOptions(external_mounts={"main": (mount,)})) as env:
            info = await env.info()
            spec = platform.spec_of(info.services[0].instance_id)
            assert mount in spec.mounts
            assert sum(v.key == key for v in spec.mounts) == 1
        assert (await fleet.drain(2)).clean
    assert key in tree.dirs
    assert tree.owners[key] == "123:456"
    assert tree.modes[key] == "0750"
    assert not any(key in event for event in tree.events)
    assert not platform.iids()


def test_external_mount_requires_storage_capability(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
) -> None:
    cfg, platform, _ = deployment
    platform.caps = replace(platform.caps, shared_volume=False)
    manager = Manager(cfg, platform=platform)
    plan = replace(task(), external_mounts={"main": (SharedVolume("external/data", "/data", True),)})
    request = RunRequest(plan, "mount")
    with pytest.raises(FlotillaError, match="external shared volumes"):
        manager.plan(request)
    assert platform.calls["create"] == 0


def test_tmpfs_budget_uses_final_resource_defaults_and_overrides(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
) -> None:
    cfg, platform, _ = deployment
    platform.caps = replace(platform.caps, native_tmpfs=True, filesystem_limits=INTERNAL_LIMITS)
    manager = Manager(cfg, platform=platform)
    base = task()
    unit = base.units["main"]
    # Planning resolved the memory; an unsized tmpfs took half of it, and admission checks that size.
    sized = replace(
        base,
        units={"main": replace(unit, tmpfs_mounts=(TmpfsMount("/tmp", 1024**3),), resources=Resources("1", "2Gi"))},
    )
    assert manager.plan(RunRequest(sized, "budget")).units["main"].resources.memory == "2Gi"
    too_small = replace(
        base,
        units={"main": replace(unit, tmpfs_mounts=(TmpfsMount("/tmp", 1024**3),), resources=Resources("1", "32Mi"))},
    )
    with pytest.raises(FlotillaError, match="capacities exceed") as failure:
        manager.plan(RunRequest(too_small, "budget"))
    assert not failure.value.retryable and platform.calls["create"] == 0


@pytest.mark.asyncio
async def test_readonly_directory_transfers_use_scratch_and_preserve_environment(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, platform, tree = deployment
    cfg = cfg.model_copy(
        update={
            "opensandbox": cfg.opensandbox_settings().model_copy(update={"filesystem_protocol": "sandbox-system-v1"})
        }
    )
    platform.caps = cfg.platform_capabilities()
    base = task()
    unit = base.units["main"]
    prepared = replace(
        base,
        units={
            "main": replace(
                unit,
                readonly_rootfs=True,
                tmpfs_mounts=(TmpfsMount("/tmp", 1024**2),),
                resources=Resources(cpu="1", memory="1Gi"),  # room for the framework's /.flotilla tmpfs
                context=replace(unit.context, uid=1000, gid=1001),
            )
        },
    )
    source = tmp_path / "source"
    source.mkdir()
    (source / "result.txt").write_text("contents")
    scratch: list[str] = []
    files = platform.files

    def recording(handle: InstanceHandle) -> FileRoot:
        root = files(handle)
        get_tree = root.get_tree

        async def get(key: str, target: Path, **kwargs: Any) -> list[str]:
            scratch.append(kwargs["scratch_dir"])
            return await get_tree(key, target, **kwargs)

        root.get_tree = get  # type: ignore[method-assign]
        return root

    monkeypatch.setattr(platform, "files", recording)
    async with Fleet(config=cfg) as fleet:
        async with environment(fleet, FixtureRequest(prepared, "readonly-transfer")) as env:
            await env.agent.upload_dir(source, "/tmp/upload")
            destination = tmp_path / "download"
            await env.agent.download_dir("/tmp/upload", destination)
            assert (destination / "result.txt").read_text() == "contents"
        assert (await fleet.drain(2)).clean
    assert scratch == ["/.flotilla"]  # a read-only root stages archives in the framework's tmpfs
    assert not platform.iids()
    assert not any("/_runtime/" in directory for directory in tree.dirs)
