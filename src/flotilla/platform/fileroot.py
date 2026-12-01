"""File roots: places files can live, addressed by keys relative to the root."""

from __future__ import annotations

import io
import os
import shutil
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from flotilla._io import owned_io
from flotilla.models.platform import ErrorCategory, FlotillaError, Stage

MAX_TRANSFER_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True)
class FileStat:
    """Metadata of one entry in a file root."""

    mode: int
    uid: int
    gid: int
    size: int


def key_parts(key: str) -> list[str]:
    """Path segments of `key`. Keys are relative without `..`; the empty string is the root itself."""
    parts = key.split("/") if key else []
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"invalid volume key: {key!r}")
    return parts


@runtime_checkable
class FileRoot(Protocol):
    """A place files can live. Every key is relative to the root; `""` is the root itself.

    `stage` is the lifecycle stage failures are reported on.
    """

    async def exists(self, key: str, *, stage: Stage) -> bool:
        """Whether `key` exists."""
        ...

    async def stat(self, key: str, *, stage: Stage) -> FileStat:
        """Permission bits, owner and size of `key`; a missing entry raises `FlotillaError`."""
        ...

    async def mkdir(self, key: str, *, stage: Stage) -> None:
        """Create directory `key` together with its missing parents."""
        ...

    async def write(self, key: str, data: bytes, *, mode: int, uid: int, gid: int, stage: Stage) -> None:
        """Write one file, owned by `uid:gid` with permission bits `mode`. The parent must exist."""
        ...

    async def read(self, key: str, *, stage: Stage) -> bytes:
        """Content of one file."""
        ...

    async def put_tree(
        self, source: Path | None, key: str, *, uid: int, gid: int, stage: Stage, scratch_dir: str = "/tmp"
    ) -> None:
        """Place a local directory into directory `key`, or a local file at `key` itself, written as `uid:gid`.

        `source=None` only creates the empty directory. `scratch_dir` is where a sandbox root stages the archive.
        """
        ...

    async def get_tree(self, key: str, target: Path, *, stage: Stage, scratch_dir: str = "/tmp") -> None:
        """Fetch directory `key` into local directory `target`."""
        ...

    async def remove(self, key: str, *, stage: Stage) -> None:
        """Delete a file or a whole directory; a missing entry is not an error. The root itself is refused."""
        ...

    async def list(self, key: str, *, stage: Stage) -> list[str]:
        """Names of the entries directly under directory `key`, sorted."""
        ...


def pack_dir(root: Path) -> bytes:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("directory transfer requires a real directory")
    buf = io.BytesIO()
    size = 0
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for current, dirs, files in os.walk(root, followlinks=False):
            for name in sorted([*dirs, *files]):
                path = Path(current) / name
                info = path.lstat()
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    raise ValueError("directory transfers reject links and special files")
                size += info.st_size if stat.S_ISREG(info.st_mode) else 0
                if size > MAX_TRANSFER_BYTES:
                    raise ValueError("directory exceeds transfer limit")
                archive.add(path, arcname=str(path.relative_to(root)), recursive=False, filter=_neutral_owner)
    data = buf.getvalue()
    if len(data) > MAX_TRANSFER_BYTES:
        raise ValueError("archive exceeds transfer limit")
    return data


def _neutral_owner(info: tarfile.TarInfo) -> tarfile.TarInfo:
    # Client-side uids are meaningless on the platform; extraction under a unit identity sets the
    # real owner anyway, and the anchor's root extraction would otherwise honor them.
    info.uid = 0
    info.gid = 0
    return info


def pack_file(path: Path, name: str) -> bytes:
    """One regular file as a single-member archive, which extracts to `name` in a target parent."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("file transfer requires a real file")
    info = path.stat()
    if info.st_size > MAX_TRANSFER_BYTES:
        raise ValueError("file exceeds transfer limit")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        archive.add(path, arcname=name, recursive=False, filter=_neutral_owner)
    return buf.getvalue()


def unpack_dir(data: bytes, root: Path) -> None:
    if root.is_symlink():
        raise ValueError("directory destination is a symlink")
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    total = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for member in archive:
            total += member.size
            target = root / member.name
            if total > MAX_TRANSFER_BYTES or not target.resolve().is_relative_to(root):
                raise ValueError("unsafe archive path or oversized directory")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink():
                    raise ValueError("archive destination is a symlink")
                stream = archive.extractfile(member)
                assert stream is not None
                target.write_bytes(stream.read())
                target.chmod(member.mode & 0o777)
            else:
                raise ValueError("directory transfers reject links and special files")


class LocalRoot:
    """A local directory as a file root (tests, offline tools). Ownership changes need the privilege to make them."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _local(self, key: str) -> Path:
        return self.path.joinpath(*key_parts(key))

    async def exists(self, key: str, *, stage: Stage) -> bool:
        path = self._local(key)
        return await owned_io(os.path.lexists, path)

    async def stat(self, key: str, *, stage: Stage) -> FileStat:
        path = self._local(key)
        try:
            info = await owned_io(path.lstat)
        except FileNotFoundError as exc:
            raise FlotillaError(
                f"no such entry: {key}", stage=stage, category=ErrorCategory.NOT_FOUND, retryable=False
            ) from exc
        return FileStat(stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, info.st_size)

    async def mkdir(self, key: str, *, stage: Stage) -> None:
        path = self._local(key)
        await owned_io(path.mkdir, parents=True, exist_ok=True)

    async def write(self, key: str, data: bytes, *, mode: int, uid: int, gid: int, stage: Stage) -> None:
        path = self._local(key)

        def write() -> None:
            path.write_bytes(data)
            info = path.stat()
            if (info.st_uid, info.st_gid) != (uid, gid):
                os.chown(path, uid, gid)
            path.chmod(mode)  # last: chown may clear setuid/setgid

        await owned_io(write)

    async def read(self, key: str, *, stage: Stage) -> bytes:
        path = self._local(key)
        return await owned_io(path.read_bytes)

    async def put_tree(
        self, source: Path | None, key: str, *, uid: int, gid: int, stage: Stage, scratch_dir: str = "/tmp"
    ) -> None:
        target = self._local(key)

        def put() -> None:
            if source is None:
                target.mkdir(parents=True, exist_ok=True)
            elif source.is_file():
                data = pack_file(source, target.name)
                unpack_dir(data, target.parent)
            else:
                unpack_dir(pack_dir(source), target)

        await owned_io(put)

    async def get_tree(self, key: str, target: Path, *, stage: Stage, scratch_dir: str = "/tmp") -> None:
        source = self._local(key)
        data = await owned_io(pack_dir, source)
        await owned_io(unpack_dir, data, target)

    async def remove(self, key: str, *, stage: Stage) -> None:
        if not key:
            raise ValueError("refusing to remove the shared root itself")
        path = self._local(key)

        def remove() -> None:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)

        await owned_io(remove)

    async def list(self, key: str, *, stage: Stage) -> list[str]:
        path = self._local(key)
        return sorted(await owned_io(os.listdir, path))
