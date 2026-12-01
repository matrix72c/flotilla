"""Directory transfer as one tar archive: what `pack_dir` refuses to pack and `unpack_dir` refuses to extract."""

from __future__ import annotations

import io
import os
import socket
import stat
import tarfile
from pathlib import Path

import pytest

from flotilla.platform import fileroot as transfer
from flotilla.platform.fileroot import pack_dir, unpack_dir


def archive(*members: tuple[tarfile.TarInfo, bytes | None]) -> bytes:
    """A tar built member by member, so a test can declare what no real directory would produce."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for info, data in members:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


def member(name: str, data: bytes = b"", mode: int = 0o644) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    return info, data


def special(name: str, kind: bytes, link: str = "") -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = link
    return info, None


def plant(root: Path, kind: str) -> None:
    if kind == "file link":
        (root / "link").symlink_to(root / "a.txt")
    elif kind == "directory link":
        (root / "dirlink").symlink_to(root, target_is_directory=True)
    elif kind == "fifo":
        os.mkfifo(root / "pipe")
    elif kind == "socket":
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(root / "sock"))
        listener.close()  # the socket file stays behind


def test_a_tree_round_trips_with_its_nested_directories_and_modes(tmp_path: Path) -> None:
    """The pair is a transfer: what was packed, and nothing else, is what waits at the destination."""
    source = tmp_path / "source"
    (source / "nested" / "empty").mkdir(parents=True)
    (source / "run.sh").write_bytes(b"#!/bin/sh\n")
    (source / "run.sh").chmod(0o755)
    (source / "nested" / "data.bin").write_bytes(bytes(range(256)))
    target = tmp_path / "target"
    unpack_dir(pack_dir(source), target)
    assert sorted(str(path.relative_to(target)) for path in target.rglob("*")) == [
        "nested",
        "nested/data.bin",
        "nested/empty",
        "run.sh",
    ]
    assert (target / "run.sh").read_bytes() == b"#!/bin/sh\n"
    assert stat.S_IMODE((target / "run.sh").stat().st_mode) == 0o755
    assert (target / "nested" / "data.bin").read_bytes() == bytes(range(256))


def test_unpack_refuses_every_member_naming_a_path_outside_the_destination(tmp_path: Path) -> None:
    """Relative climbs and absolute names are refused alike, before the member's first byte is written."""
    target = tmp_path / "dst"
    for name in ("../escape", "nested/../../escape", str(tmp_path / "escape")):
        with pytest.raises(ValueError, match="unsafe archive path"):
            unpack_dir(archive(member(name, b"escaped"), member("keep.txt", b"kept")), target)
    assert not (tmp_path / "escape").exists()
    assert not (target / "keep.txt").exists()


@pytest.mark.parametrize(
    "kind",
    [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE],
    ids=["symlink", "hardlink", "fifo", "device"],
)
@pytest.mark.parametrize("link", ["keep.txt", "/etc/passwd", "../../outside"], ids=["within", "absolute", "climb"])
def test_unpack_refuses_link_and_special_members_before_creating_anything_for_them(
    tmp_path: Path, kind: bytes, link: str
) -> None:
    """Only directories and regular files are extracted: no link is created for a member to write through later."""
    target = tmp_path / "dst"
    with pytest.raises(ValueError, match="reject links and special files"):
        unpack_dir(archive(member("keep.txt", b"kept"), special("link", kind, link)), target)
    assert (target / "keep.txt").read_bytes() == b"kept"
    assert not (target / "link").exists() and not (target / "link").is_symlink()


def test_unpack_refuses_to_write_through_a_link_at_the_destination_that_leaves_the_tree(tmp_path: Path) -> None:
    """A link planted where a member is going would carry the bytes elsewhere: the resolved destination decides."""
    target = tmp_path / "dst"
    target.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"original")
    (target / "planted.txt").symlink_to(outside)
    (tmp_path / "outside-dir").mkdir()
    (target / "sub").symlink_to(tmp_path / "outside-dir", target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe archive path"):
        unpack_dir(archive(member("planted.txt", b"replaced")), target)
    with pytest.raises(ValueError, match="unsafe archive path"):
        unpack_dir(archive(member("sub/escape.txt", b"escaped")), target)
    assert outside.read_bytes() == b"original"
    assert not (tmp_path / "outside-dir" / "escape.txt").exists()


def test_unpack_refuses_a_link_at_the_destination_even_within_the_tree(tmp_path: Path) -> None:
    """A link that stays inside the tree still lands the bytes in a file the archive never named."""
    target = tmp_path / "dst"
    target.mkdir()
    (target / "keep.txt").write_bytes(b"original")
    (target / "planted.txt").symlink_to(target / "keep.txt")
    with pytest.raises(ValueError, match="archive destination is a symlink"):
        unpack_dir(archive(member("planted.txt", b"replaced")), target)
    assert (target / "keep.txt").read_bytes() == b"original"
    assert (target / "planted.txt").is_symlink()


def test_unpack_refuses_a_symlinked_destination(tmp_path: Path) -> None:
    """The destination itself is not followed: a link to a directory is refused, not resolved and filled."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="destination is a symlink"):
        unpack_dir(archive(member("a.txt", b"a")), link)
    assert not any(real.iterdir())


def test_unpack_refuses_members_whose_declared_sizes_pass_the_transfer_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Declared sizes are summed as members are read: the limit holds however many members share it."""
    monkeypatch.setattr(transfer, "MAX_TRANSFER_BYTES", 1024)
    target = tmp_path / "dst"
    with pytest.raises(ValueError, match="oversized"):
        unpack_dir(archive(member("first.bin", b"a" * 600), member("second.bin", b"b" * 600)), target)
    assert (target / "first.bin").read_bytes() == b"a" * 600
    assert not (target / "second.bin").exists()
    with pytest.raises(ValueError, match="oversized"):
        unpack_dir(archive(member("big.bin", b"x" * 4096)), target)
    assert not (target / "big.bin").exists()


@pytest.mark.parametrize("kind", ["file link", "directory link", "fifo", "socket"])
def test_pack_refuses_a_link_or_special_file_anywhere_in_the_tree(tmp_path: Path, kind: str) -> None:
    """Only directories and regular files are packed, at any depth: one link or device stops the transfer."""
    source = tmp_path / "source" / "nested"
    source.mkdir(parents=True)
    (source / "a.txt").write_bytes(b"a")
    plant(source, kind)
    with pytest.raises(ValueError, match="reject links and special files"):
        pack_dir(tmp_path / "source")


@pytest.mark.parametrize("shape", ["symlink", "file", "missing"])
def test_pack_requires_a_real_directory_for_the_root(tmp_path: Path, shape: str) -> None:
    """The root is neither followed nor created: a link to a directory, a file and a missing path are all refused."""
    real = tmp_path / "real"
    real.mkdir()
    if shape == "symlink":
        root = tmp_path / "link"
        root.symlink_to(real, target_is_directory=True)
    elif shape == "file":
        root = tmp_path / "file.txt"
        root.write_bytes(b"not a directory")
    else:
        root = tmp_path / "missing"
    with pytest.raises(ValueError, match="requires a real directory"):
        pack_dir(root)


def test_pack_refuses_a_tree_whose_files_pass_the_transfer_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The files' sizes are summed while packing, so a transfer stops growing at the limit."""
    monkeypatch.setattr(transfer, "MAX_TRANSFER_BYTES", 1024)
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.bin").write_bytes(b"a" * 600)
    (source / "b.bin").write_bytes(b"b" * 600)
    with pytest.raises(ValueError, match="directory exceeds transfer limit"):
        pack_dir(source)


def test_pack_refuses_an_archive_that_passes_the_transfer_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limit is on the bytes transferred, headers and padding included; the limit itself is allowed."""
    # An archive is padded to tar's 10240-byte record, so this small tree already fills one record exactly.
    monkeypatch.setattr(transfer, "MAX_TRANSFER_BYTES", 10240)
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.bin").write_bytes(b"a" * 512)
    assert len(pack_dir(source)) == 10240  # exactly at the limit is transferred
    (source / "a.bin").write_bytes(b"a" * 8704)  # under the limit by itself; its archive is two records
    with pytest.raises(ValueError, match="archive exceeds transfer limit"):
        pack_dir(source)
