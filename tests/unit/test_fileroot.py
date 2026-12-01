"""`FileRoot` behavior shared by `SandboxRoot` (on the fake platform's shared tree) and `LocalRoot`."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from flotilla.platform.base import (
    ExternalPolicy,
    FlotillaError,
    InstanceSpec,
    Resources,
    SharedVolume,
)
from flotilla.platform.fileroot import FileRoot, LocalRoot
from flotilla.platform.sandbox_root import SandboxRoot
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree

UID, GID = os.getuid(), os.getgid()


@pytest_asyncio.fixture(params=["sandbox", "local"])
async def root(
    request: pytest.FixtureRequest, platform: FakePlatform, clock: ManualClock, tmp_path: Path
) -> AsyncIterator[FileRoot]:
    if request.param == "local":
        yield LocalRoot(tmp_path / "root")
        return
    SharedTree(platform)
    handle = await platform.create(
        InstanceSpec(
            image="img@sha256:abc",
            entrypoint=("/bin/sleep", "infinity"),
            labels={},
            timeout_seconds=600,
            resources=Resources(cpu="0.5", memory="512Mi"),
            volumes=(SharedVolume(key="", mount_path="/storage", read_only=False),),
            external=ExternalPolicy(mode="none"),
        )
    )
    yield SandboxRoot(platform, handle, "/storage", clock=clock)


@pytest.mark.asyncio
async def test_is_a_file_root(root: FileRoot) -> None:
    assert isinstance(root, FileRoot)


@pytest.mark.asyncio
async def test_mkdir_creates_parents_and_lists_entries(root: FileRoot) -> None:
    await root.mkdir("", stage="prepare")
    await root.mkdir("a/b/c", stage="prepare")
    await root.mkdir("a/d", stage="prepare")
    assert await root.exists("a/b/c", stage="run")
    assert await root.list("a", stage="run") == ["b", "d"]


@pytest.mark.asyncio
async def test_write_read_and_stat(root: FileRoot) -> None:
    await root.mkdir("dir", stage="prepare")
    await root.write("dir/file", b"hello", mode=0o640, uid=UID, gid=GID, stage="prepare")
    assert await root.read("dir/file", stage="run") == b"hello"
    info = await root.stat("dir/file", stage="run")
    assert (info.mode, info.uid, info.gid, info.size) == (0o640, UID, GID, 5)


@pytest.mark.asyncio
async def test_missing_entries(root: FileRoot) -> None:
    await root.mkdir("", stage="prepare")
    assert not await root.exists("nope", stage="run")
    with pytest.raises(FlotillaError):
        await root.stat("nope", stage="run")


@pytest.mark.asyncio
async def test_remove_deletes_a_whole_directory_and_refuses_the_root(root: FileRoot) -> None:
    await root.mkdir("a/b", stage="prepare")
    await root.write("a/b/f", b"x", mode=0o644, uid=UID, gid=GID, stage="prepare")
    await root.remove("a", stage="run")
    assert not await root.exists("a", stage="run")
    await root.remove("a", stage="run")  # already gone
    with pytest.raises(ValueError):
        await root.remove("", stage="run")


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["..", "a/../b", "/abs", "a//b", "a/", "./a"])
async def test_rejects_keys_outside_the_root(root: FileRoot, key: str) -> None:
    with pytest.raises(ValueError):
        await root.mkdir(key, stage="prepare")


@pytest.mark.asyncio
async def test_put_tree_places_a_directory_a_file_or_an_empty_directory(root: FileRoot, tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "data.txt").write_bytes(b"data")
    single = tmp_path / "single.txt"
    single.write_bytes(b"one")
    await root.mkdir("", stage="prepare")
    await root.put_tree(source, "tree", uid=UID, gid=GID, stage="upload")
    await root.put_tree(single, "files/single.txt", uid=UID, gid=GID, stage="upload")
    await root.put_tree(None, "empty", uid=UID, gid=GID, stage="upload")
    assert await root.read("tree/nested/data.txt", stage="run") == b"data"
    assert await root.read("files/single.txt", stage="run") == b"one"
    assert await root.list("empty", stage="run") == []


@pytest.mark.asyncio
async def test_local_get_tree_round_trips(tmp_path: Path) -> None:
    root = LocalRoot(tmp_path / "root")
    source = tmp_path / "source"
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "data.txt").write_bytes(b"data")
    await root.put_tree(source, "tree", uid=UID, gid=GID, stage="upload")
    await root.get_tree("tree", tmp_path / "back", stage="run")
    assert (tmp_path / "back" / "nested" / "data.txt").read_bytes() == b"data"
