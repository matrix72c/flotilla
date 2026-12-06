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
from flotilla.models.platform import ErrorCategory, FlotillaError

MAX_TRANSFER_BYTES = 512 * 1024 * 1024  # one file put through the file interface, or one archive fetched


@dataclass(frozen=True)
class FileStat:
    """Metadata of one entry in a file root."""

    mode: int
    uid: int
    gid: int
    size: int


@dataclass(frozen=True)
class TreeEntry:
    """One entry of a local tree put into a file root: its path below the tree's root and its permission bits."""

    parts: tuple[str, ...]
    mode: int
    is_dir: bool


def scan_tree(source: Path) -> tuple[TreeEntry, ...]:
    """The local file or directory `source` and everything below it, parents before children.

    The first entry is `source` itself (`parts == ()`). Links and special files are refused, and so is any one
    file over `MAX_TRANSFER_BYTES`; a directory may be any size.
    """
    info = source.lstat()
    if stat.S_ISREG(info.st_mode):
        if info.st_size > MAX_TRANSFER_BYTES:
            raise ValueError("file exceeds transfer limit")
        return (TreeEntry((), info.st_mode & 0o7777, False),)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("directory transfer requires a real directory or a regular file")
    entries = [TreeEntry((), info.st_mode & 0o7777, True)]
    for current, dirs, files in os.walk(source, followlinks=False):
        for name in sorted(dirs):
            path = Path(current) / name
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("directory transfers reject links and special files")
            entries.append(TreeEntry(path.relative_to(source).parts, info.st_mode & 0o7777, True))
        for name in sorted(files):
            path = Path(current) / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("directory transfers reject links and special files")
            if info.st_size > MAX_TRANSFER_BYTES:
                raise ValueError("file exceeds transfer limit")
            entries.append(TreeEntry(path.relative_to(source).parts, info.st_mode & 0o7777, False))
    return tuple(entries)


def key_parts(key: str) -> list[str]:
    """Path segments of `key`. Keys are relative without `..`; the empty string is the root itself."""
    parts = key.split("/") if key else []
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"invalid volume key: {key!r}")
    return parts


@runtime_checkable
class FileRoot(Protocol):
    """A place files can live. Every key is relative to the root; `""` is the root itself.

    A failure raises `FlotillaError` without a stage: a root does not know which stage of a trial the
    call belongs to, so the core sets it (`at_stage`) where it makes the call.
    """

    async def exists(self, key: str) -> bool:
        """Whether `key` exists."""
        ...

    async def stat(self, key: str) -> FileStat:
        """Permission bits, owner and size of `key`; a missing entry raises `FlotillaError`."""
        ...

    async def mkdir(self, key: str) -> None:
        """Create directory `key` together with its missing parents."""
        ...

    async def write(self, key: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        """Write one file, owned by `uid:gid` with permission bits `mode`. The parent must exist."""
        ...

    async def read(self, key: str) -> bytes:
        """Content of one file."""
        ...

    async def put_tree(self, source: Path | None, key: str, *, uid: int, gid: int) -> None:
        """Place a local file or directory into the root, written as `uid:gid`: a directory source into directory
        `key`, a file source at `key` itself. `source=None` only creates the empty directory `key`.

        Entries keep their permission bits; links and special files are refused.
        """
        ...

    async def get_tree(self, key: str, target: Path, *, scratch_dir: str = "/tmp") -> None:
        """Fetch directory `key` into local directory `target`."""
        ...

    async def remove(self, key: str) -> None:
        """Delete a file or a whole directory; a missing entry is not an error. The root itself is refused."""
        ...

    async def list(self, key: str) -> list[str]:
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
    # Client-side uids are meaningless on the platform; extraction under a unit identity sets the real owner.
    info.uid = 0
    info.gid = 0
    return info


def unpack_dir(data: bytes, root: Path) -> list[str]:
    """Extract a tar archive of a sandbox directory into local `root`; return the members skipped.

    Harbor's rules for a tree read out of a sandbox: directories and regular files are extracted, a
    hard link becomes a copy of the file it names, and a symbolic link is kept as a link when it
    points inside `root`. A link pointing outside `root`, and a special file, are skipped one by one
    rather than refusing the whole archive: the tree is what the agent left, and one entry it planted
    must not make the rest unreadable. Links are checked again once everything is extracted, so a
    later member cannot turn an earlier link into one that leaves `root`.

    A member naming a path outside `root`, a destination already present as a link, or an archive
    past the transfer limit still raises: an archive packed from a real directory has none of them.
    """
    if root.is_symlink():
        raise ValueError("directory destination is a symlink")
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()

    def inside(path: Path) -> bool:
        return Path(os.path.normpath(path)).is_relative_to(root) and path.resolve().is_relative_to(root)

    total = 0
    skipped: list[str] = []
    links: list[Path] = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for member in archive:
            total += member.size
            target = root / member.name
            if total > MAX_TRANSFER_BYTES or not inside(target):
                raise ValueError("unsafe archive path or oversized directory")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if member.issym():
                if os.path.isabs(member.linkname) or not inside(target.parent / member.linkname):
                    skipped.append(member.name)
                    continue
            elif member.islnk():
                source = root / member.linkname
                if not inside(source) or source.is_symlink() or not source.is_file():
                    skipped.append(member.name)
                    continue
            elif not member.isfile():
                skipped.append(member.name)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                raise ValueError("archive destination is a symlink")
            if member.issym():
                target.symlink_to(member.linkname)
                links.append(target)
                continue
            if member.islnk():
                content = (root / member.linkname).read_bytes()
            else:
                stream = archive.extractfile(member)
                assert stream is not None
                content = stream.read()
            target.write_bytes(content)
            target.chmod(member.mode & 0o777)
    for link in links:
        if not inside(link.parent / os.readlink(link)):
            link.unlink()
            skipped.append(str(link.relative_to(root)))
    return skipped


class LocalRoot:
    """A local directory as a file root (tests, offline tools). Ownership changes need the privilege to make them."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _local(self, key: str) -> Path:
        return self.path.joinpath(*key_parts(key))

    async def exists(self, key: str) -> bool:
        path = self._local(key)
        return await owned_io(os.path.lexists, path)

    async def stat(self, key: str) -> FileStat:
        path = self._local(key)
        try:
            info = await owned_io(path.lstat)
        except FileNotFoundError as exc:
            raise FlotillaError(f"no such entry: {key}", category=ErrorCategory.NOT_FOUND, retryable=False) from exc
        return FileStat(stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, info.st_size)

    async def mkdir(self, key: str) -> None:
        path = self._local(key)
        await owned_io(path.mkdir, parents=True, exist_ok=True)

    async def write(self, key: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        await owned_io(_put_file, self._local(key), data, mode, uid, gid)

    async def read(self, key: str) -> bytes:
        path = self._local(key)
        return await owned_io(path.read_bytes)

    async def put_tree(self, source: Path | None, key: str, *, uid: int, gid: int) -> None:
        target = self._local(key)

        def put() -> None:
            if source is None:
                _make_dir(target, 0o755, uid, gid)
            elif source.is_file():
                _make_dir(target.parent, 0o755, uid, gid)
                _put_file(target, source.read_bytes(), scan_tree(source)[0].mode, uid, gid)
            else:
                for entry in scan_tree(source):
                    path = target.joinpath(*entry.parts)
                    if entry.is_dir:
                        _make_dir(path, entry.mode, uid, gid)
                    else:
                        _put_file(path, source.joinpath(*entry.parts).read_bytes(), entry.mode, uid, gid)

        await owned_io(put)

    async def get_tree(self, key: str, target: Path, *, scratch_dir: str = "/tmp") -> None:
        source = self._local(key)
        data = await owned_io(pack_dir, source)
        await owned_io(unpack_dir, data, target)

    async def remove(self, key: str) -> None:
        if not key:
            raise ValueError("refusing to remove the shared root itself")
        path = self._local(key)

        def remove() -> None:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)

        await owned_io(remove)

    async def list(self, key: str) -> list[str]:
        path = self._local(key)
        return sorted(await owned_io(os.listdir, path))


def _put_file(path: Path, data: bytes, mode: int, uid: int, gid: int) -> None:
    path.write_bytes(data)
    info = path.stat()
    if (info.st_uid, info.st_gid) != (uid, gid):
        os.chown(path, uid, gid)
    path.chmod(mode)  # last: chown may clear setuid/setgid


def _make_dir(path: Path, mode: int, uid: int, gid: int) -> None:
    """Like `mkdir -p` done for `uid:gid`: a directory that exists already keeps its mode and owner."""
    created = not path.exists()
    path.mkdir(parents=True, exist_ok=True)
    if created:
        os.chown(path, uid, gid)
        path.chmod(mode)
