"""`FileRoot` behavior shared by `SandboxRoot` (on the fake platform's shared tree) and `LocalRoot`."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from flotilla.platform.base import (
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    InstanceSpec,
    Resources,
    SharedVolume,
)
from flotilla.platform.fileroot import FileRoot, LocalRoot
from flotilla.platform.sandbox_root import SandboxRoot
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree

UID, GID = os.getuid(), os.getgid()


async def storage_root(platform: FakePlatform, clock: ManualClock) -> SandboxRoot:
    """A sandbox mounting the whole shared tree at `/storage`, as a storage sandbox mounts a trial's directory."""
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
    return SandboxRoot(platform, handle, "/storage", clock=clock)


@pytest_asyncio.fixture(params=["sandbox", "local"])
async def root(
    request: pytest.FixtureRequest, platform: FakePlatform, clock: ManualClock, tmp_path: Path
) -> AsyncIterator[FileRoot]:
    if request.param == "local":
        yield LocalRoot(tmp_path / "root")
        return
    yield await storage_root(platform, clock)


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
async def test_put_tree_keeps_permission_bits_and_empty_directories_and_refuses_links(
    root: FileRoot, tmp_path: Path
) -> None:
    source = tmp_path / "tree"
    (source / "bin").mkdir(parents=True)
    (source / "bin" / "run.sh").write_text("#!/bin/sh\n")
    (source / "bin" / "run.sh").chmod(0o755)
    (source / "secret").write_bytes(b"s")
    (source / "secret").chmod(0o600)
    (source / "empty").mkdir()
    await root.put_tree(source, "tree", uid=UID, gid=GID, stage="upload")
    assert (await root.stat("tree/bin/run.sh", stage="run")).mode == 0o755
    assert (await root.stat("tree/secret", stage="run")).mode == 0o600
    assert await root.list("tree/empty", stage="run") == []
    (source / "link").symlink_to("bin")
    with pytest.raises(ValueError, match="links"):
        await root.put_tree(source, "again", uid=UID, gid=GID, stage="upload")
    assert not await root.exists("again", stage="run")  # refused before anything was written


@pytest.mark.asyncio
async def test_sandbox_put_tree_creates_every_directory_before_any_file(
    platform: FakePlatform, clock: ManualClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the file interface alone, in the order a filesystem needs: each directory, level by level, before
    anything is put below it. No command runs."""
    order: list[str] = []
    make_dir, write_file = platform.make_dir, platform.write_file

    async def directory(handle: InstanceHandle, path: str, *, mode: int, uid: int, gid: int) -> None:
        order.append(f"dir {path}")
        await make_dir(handle, path, mode=mode, uid=uid, gid=gid)

    async def write(handle: InstanceHandle, path: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        order.append(f"file {path}")
        await write_file(handle, path, data, mode=mode, uid=uid, gid=gid)

    monkeypatch.setattr(platform, "make_dir", directory)
    monkeypatch.setattr(platform, "write_file", write)
    root = await storage_root(platform, clock)
    source = tmp_path / "source"
    (source / "a" / "b").mkdir(parents=True)
    (source / "a" / "b" / "f.txt").write_text("f")
    (source / "a" / "g.txt").write_text("g")
    (source / "top.txt").write_text("t")
    await root.put_tree(source, "tree", uid=UID, gid=GID, stage="upload")
    assert set(order[:3]) == {"dir /storage/tree", "dir /storage/tree/a", "dir /storage/tree/a/b"}
    assert set(order[3:]) == {
        "file /storage/tree/a/b/f.txt",
        "file /storage/tree/a/g.txt",
        "file /storage/tree/top.txt",
    }
    assert platform.calls["exec"] == 0
    assert await root.read("tree/a/g.txt", stage="run") == b"g"


@pytest.mark.asyncio
async def test_sandbox_put_tree_creates_every_depth_whatever_order_the_source_is_read_in(
    platform: FakePlatform, clock: ManualClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`os.walk` takes sibling directories in the filesystem's order, so the deepest subtree need not be read
    last; the directories of every depth are created all the same."""
    source = tmp_path / "source"
    (source / "deep" / "x" / "y" / "z").mkdir(parents=True)
    (source / "deep" / "x" / "y" / "z" / "f.txt").write_text("f")
    (source / "shallow" / "p").mkdir(parents=True)
    (source / "shallow" / "p" / "g.txt").write_text("g")

    def walk(top: Path, *, followlinks: bool) -> Iterator[tuple[Path, list[str], list[str]]]:
        yield top, ["deep", "shallow"], []
        yield top / "deep", ["x"], []
        yield top / "deep" / "x", ["y"], []
        yield top / "deep" / "x" / "y", ["z"], []
        yield top / "deep" / "x" / "y" / "z", [], ["f.txt"]
        yield top / "shallow", ["p"], []
        yield top / "shallow" / "p", [], ["g.txt"]

    monkeypatch.setattr("flotilla.platform.fileroot.os", SimpleNamespace(walk=walk))
    made: list[str] = []
    make_dir = platform.make_dir

    async def directory(handle: InstanceHandle, path: str, *, mode: int, uid: int, gid: int) -> None:
        made.append(path)
        await make_dir(handle, path, mode=mode, uid=uid, gid=gid)

    monkeypatch.setattr(platform, "make_dir", directory)
    root = await storage_root(platform, clock)
    await root.put_tree(source, "tree", uid=UID, gid=GID, stage="upload")
    assert set(made) == {
        "/storage/tree",
        "/storage/tree/deep",
        "/storage/tree/deep/x",
        "/storage/tree/deep/x/y",
        "/storage/tree/deep/x/y/z",
        "/storage/tree/shallow",
        "/storage/tree/shallow/p",
    }
    assert await root.read("tree/deep/x/y/z/f.txt", stage="run") == b"f"
    assert await root.read("tree/shallow/p/g.txt", stage="run") == b"g"


@pytest.mark.asyncio
async def test_local_get_tree_round_trips(tmp_path: Path) -> None:
    root = LocalRoot(tmp_path / "root")
    source = tmp_path / "source"
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "data.txt").write_bytes(b"data")
    await root.put_tree(source, "tree", uid=UID, gid=GID, stage="upload")
    await root.get_tree("tree", tmp_path / "back", stage="run")
    assert (tmp_path / "back" / "nested" / "data.txt").read_bytes() == b"data"
