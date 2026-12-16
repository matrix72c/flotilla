"""`FileRoot` behavior shared by `SandboxRoot` (on the fake platform's shared tree) and `LocalRoot`."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from flotilla.platform.base import (
    ExternalPolicy,
    InstanceHandle,
    InstanceSpec,
    Resources,
    SharedVolume,
)
from flotilla.platform.fileroot import FileRoot, LocalRoot
from flotilla.platform.toolkit import InstanceRoot, SandboxRoot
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
            mounts=(SharedVolume(key="", mount_path="/storage", read_only=False),),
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
    await root.mkdir("")
    await root.mkdir("a/b/c")
    await root.mkdir("a/d")
    assert await root.stat("a/b/c") is not None
    assert await root.list("a") == ["b", "d"]


@pytest.mark.asyncio
async def test_write_read_and_stat(root: FileRoot) -> None:
    await root.mkdir("dir")
    await root.write("dir/file", b"hello", mode=0o640, uid=UID, gid=GID)
    assert await root.read("dir/file") == b"hello"
    info = await root.stat("dir/file")
    assert info is not None
    assert (info.mode, info.uid, info.gid, info.size, info.kind) == (0o640, UID, GID, 5, "file")
    assert getattr(await root.stat("dir"), "kind", None) == "dir"


@pytest.mark.asyncio
async def test_missing_entries(root: FileRoot) -> None:
    await root.mkdir("")
    assert await root.stat("nope") is None


@pytest.mark.asyncio
async def test_remove_deletes_a_whole_directory_and_refuses_the_root(root: FileRoot) -> None:
    await root.mkdir("a/b")
    await root.write("a/b/f", b"x", mode=0o644, uid=UID, gid=GID)
    await root.remove("a")
    assert await root.stat("a") is None
    await root.remove("a")  # already gone
    with pytest.raises(ValueError):
        await root.remove("")


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["..", "a/../b", "/abs", "a//b", "a/", "./a"])
async def test_rejects_keys_outside_the_root(root: FileRoot, key: str) -> None:
    with pytest.raises(ValueError):
        await root.mkdir(key)


@pytest.mark.asyncio
async def test_put_tree_places_a_directory_a_file_or_an_empty_directory(root: FileRoot, tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "data.txt").write_bytes(b"data")
    single = tmp_path / "single.txt"
    single.write_bytes(b"one")
    await root.mkdir("")
    await root.put_tree(source, "tree", uid=UID, gid=GID)
    await root.put_tree(single, "files/single.txt", uid=UID, gid=GID)
    await root.put_tree(None, "empty", uid=UID, gid=GID)
    assert await root.read("tree/nested/data.txt") == b"data"
    assert await root.read("files/single.txt") == b"one"
    assert await root.list("empty") == []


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
    await root.put_tree(source, "tree", uid=UID, gid=GID)
    assert [(await root.stat(key) or pytest.fail(key)).mode for key in ("tree/bin/run.sh", "tree/secret")] == [
        0o755,
        0o600,
    ]
    assert await root.list("tree/empty") == []
    (source / "link").symlink_to("bin")
    with pytest.raises(ValueError, match="links"):
        await root.put_tree(source, "again", uid=UID, gid=GID)
    assert await root.stat("again") is None  # refused before anything was written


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
    await root.put_tree(source, "tree", uid=UID, gid=GID)
    assert set(order[:3]) == {"dir /storage/tree", "dir /storage/tree/a", "dir /storage/tree/a/b"}
    assert set(order[3:]) == {
        "file /storage/tree/a/b/f.txt",
        "file /storage/tree/a/g.txt",
        "file /storage/tree/top.txt",
    }
    assert platform.calls["exec"] == 0
    assert await root.read("tree/a/g.txt") == b"g"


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

    def walk(
        top: Path, *, onerror: Callable[[OSError], None], followlinks: bool
    ) -> Iterator[tuple[Path, list[str], list[str]]]:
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
    await root.put_tree(source, "tree", uid=UID, gid=GID)
    assert set(made) == {
        "/storage/tree",
        "/storage/tree/deep",
        "/storage/tree/deep/x",
        "/storage/tree/deep/x/y",
        "/storage/tree/deep/x/y/z",
        "/storage/tree/shallow",
        "/storage/tree/shallow/p",
    }
    assert await root.read("tree/deep/x/y/z/f.txt") == b"f"
    assert await root.read("tree/shallow/p/g.txt") == b"g"


@pytest.mark.asyncio
async def test_local_get_tree_round_trips(tmp_path: Path) -> None:
    root = LocalRoot(tmp_path / "root")
    source = tmp_path / "source"
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "data.txt").write_bytes(b"data")
    await root.put_tree(source, "tree", uid=UID, gid=GID)
    await root.get_tree("tree", tmp_path / "back")
    assert (tmp_path / "back" / "nested" / "data.txt").read_bytes() == b"data"


@pytest.mark.asyncio
async def test_an_instance_root_writes_as_the_owner_through_the_file_interface(
    platform: FakePlatform, clock: ManualClock
) -> None:
    """On an "exec + files" backend the owner is the identity the write is routed as (`file_owner_needs`)."""
    root = await storage_root(platform, clock)
    calls: list[tuple[str, int, int, int]] = []
    original = platform.write_file

    async def write(handle: InstanceHandle, path: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        calls.append((path, mode, uid, gid))
        await original(handle, path, data, mode=mode, uid=uid, gid=gid)

    platform.write_file = write  # type: ignore[method-assign]
    instance = InstanceRoot(platform, root.handle, clock=clock, limit=4)
    await instance.write("storage/note", b"pack", mode=0o640, uid=1001, gid=202)
    assert calls == [("/storage/note", 0o640, 1001, 202)]
    with pytest.raises(ValueError, match="transfer limit"):
        await instance.write("storage/big", b"packed", mode=0o640, uid=1001, gid=202)
