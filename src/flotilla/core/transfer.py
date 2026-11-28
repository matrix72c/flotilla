"""File and directory transfer between the client and a sandbox, as one tar archive."""

from __future__ import annotations

import io
import os
import posixpath
import stat
import tarfile
import uuid
from contextlib import suppress
from pathlib import Path

from flotilla._io import owned_io
from flotilla.core.process import BUSYBOX
from flotilla.models.plan import ExecContext
from flotilla.platform.base import RUNTIME_MOUNT, ExecResult, InstanceHandle, Platform, ProcessSpec

MAX_TRANSFER_BYTES = 512 * 1024 * 1024

# Just enough to run the image's tools; the process environment is exactly this.
_ENV: dict[str, str] = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}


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


async def upload_to_unit(
    platform: Platform,
    handle: InstanceHandle,
    source: Path | None,
    target: str,
    *,
    context: ExecContext,
    readonly_rootfs: bool,
    scratch_dir: str,
) -> None:
    """Copy one file or directory into a sandbox, as the identity that will use it.

    `source=None` only creates an empty directory. A directory source is extracted into
    `target`; a file source lands at `target` itself. The scratch archive lands where the unit
    can read it and is removed afterwards; removal must not mask the transfer error.
    """
    directory = RUNTIME_MOUNT if readonly_rootfs else scratch_dir
    scratch = f"{directory}/flotilla-{uuid.uuid4().hex}.tar"
    # A file lands at `target` itself, so its archive extracts under the target's parent.
    is_file = source is not None and source.is_file()
    root = posixpath.dirname(target) if is_file else target

    def spec(argv: tuple[str, ...]) -> ProcessSpec:
        return ProcessSpec(argv=argv, uid=context.uid, gid=context.gid, cwd="/", env=_ENV, timeout_s=120.0)

    try:
        if source is not None:
            data = (
                await owned_io(pack_file, source, posixpath.basename(target))
                if is_file
                else await owned_io(pack_dir, source)
            )
            await platform.write_file(handle, scratch, data, mode=0o600, uid=context.uid, gid=context.gid)
        _success(await platform.exec(handle, spec((BUSYBOX, "mkdir", "-p", root))))
        if source is not None:
            _success(await platform.exec(handle, spec((BUSYBOX, "tar", "-xf", scratch, "-C", root))))
    finally:
        with suppress(Exception):
            await platform.exec(handle, spec((BUSYBOX, "rm", "-f", scratch)))


def _success(result: ExecResult) -> None:
    if result.exit_code != 0 or result.timed_out:
        raise RuntimeError(f"file transfer command failed: {result.stderr[-1024:]!r}")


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
