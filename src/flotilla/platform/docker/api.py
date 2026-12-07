"""The Docker Engine API over its unix socket: requests and their error classes, archives, exec output streams.

Every failure is a `FlotillaError` whose category says what is known: a request that may have reached the daemon
and got no answer is `transient`; an answer is classified by its status. Messages carry the daemon's own short
message only for requests that carry no workload environment, and never a response body otherwise.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import posixpath
import struct
import tarfile
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from flotilla.platform.base import ErrorCategory, FlotillaError

API_VERSION = "v1.44"  # Docker Engine 25 and later
#: Requests that finish on their own: everything but an exec's output stream, which its command's deadline ends.
DEFAULT_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
STREAM_TIMEOUT = httpx.Timeout(None, connect=10.0)
MESSAGE_LIMIT = 300
#: `X-Docker-Container-Path-Stat` mode bits (Go `os.FileMode`) beyond the permission bits.
_MODE_DIR = 1 << 31
_MODE_SYMLINK = 1 << 27
_MODE_SETUID = 1 << 23
_MODE_SETGID = 1 << 22
_MODE_STICKY = 1 << 20


def _category(status: int) -> tuple[ErrorCategory, bool]:
    if status == 404:
        return ErrorCategory.NOT_FOUND, False
    if status == 429:
        return ErrorCategory.RATE_LIMITED, True
    if status >= 500:
        return ErrorCategory.TRANSIENT, True
    return ErrorCategory.INVALID, False


def _message(response: httpx.Response) -> str:
    try:
        value = response.json().get("message")
    except (ValueError, AttributeError):
        return ""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    return text if len(text) <= MESSAGE_LIMIT else text[: MESSAGE_LIMIT - 3] + "..."


def error(what: str, response: httpx.Response, *, quiet: bool = False) -> FlotillaError:
    """The daemon's answer to `what` as a classified error; `quiet` leaves the daemon's message out."""
    category, retryable = _category(response.status_code)
    detail = "" if quiet else _message(response)
    return FlotillaError(
        f"docker {what}: HTTP {response.status_code}" + (f": {detail}" if detail else ""),
        category=category,
        retryable=retryable,
    )


def unanswered(what: str, exc: httpx.HTTPError) -> FlotillaError:
    """No answer: the daemon may or may not have acted."""
    return FlotillaError(f"docker {what}: {type(exc).__name__}", category=ErrorCategory.TRANSIENT, retryable=True)


class DockerApi:
    """One HTTP client over the daemon's socket. `transport` is for tests (`httpx.MockTransport`)."""

    def __init__(self, socket: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(
            transport=transport or httpx.AsyncHTTPTransport(uds=socket),
            base_url=f"http://docker/{API_VERSION}",
            timeout=DEFAULT_TIMEOUT,
            # An exec's output stream holds its connection for the whole command; the exec pacing bounds them.
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=32),
            trust_env=False,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        what: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        ok: Sequence[int] = (200, 201, 204),
        quiet: bool = False,
    ) -> httpx.Response:
        """Send once and return the answer when its status is in `ok`; raise the classified error otherwise."""
        try:
            response = await self._client.request(
                method, path, params=params, json=json_body, content=content, headers=headers
            )
        except httpx.HTTPError as exc:
            raise unanswered(what, exc) from None
        if response.status_code not in ok:
            raise error(what, response, quiet=quiet)
        return response

    async def json(self, method: str, path: str, what: str, **kwargs: Any) -> Any:
        response = await self.request(method, path, what, **kwargs)
        try:
            return response.json()
        except ValueError:
            raise FlotillaError(
                f"docker {what}: response is not JSON", category=ErrorCategory.TRANSIENT, retryable=True
            ) from None

    @asynccontextmanager
    async def stream(self, path: str, what: str, *, json_body: Any) -> AsyncIterator[httpx.Response]:
        """POST and hold the response open for its streamed body (an exec's output)."""
        try:
            async with self._client.stream("POST", path, json=json_body, timeout=STREAM_TIMEOUT) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise error(what, response)
                yield response
        except httpx.HTTPError as exc:
            raise unanswered(what, exc) from None

    # Archives: files go in and out of a container as tar streams, with the owner and mode in their headers.

    async def put_archive(self, iid: str, directory: str, data: bytes) -> None:
        """Unpack `data` into existing `directory`. A directory is never replaced by a file or the other way round."""
        await self.request(
            "PUT",
            f"{container_path(iid)}/archive",
            f"put archive into {directory}",
            params={"path": directory, "noOverwriteDirNonDir": "1"},
            content=data,
            headers={"Content-Type": "application/x-tar"},
        )

    async def get_archive(self, iid: str, path: str, *, limit: int | None) -> bytes:
        """The tar stream of `path`, refused once it passes `limit` bytes."""
        what = f"get archive of {path}"
        url = f"{container_path(iid)}/archive"
        body = bytearray()
        try:
            async with self._client.stream("GET", url, params={"path": path}) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise error(what, response)
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if limit is not None and len(body) > limit:
                        raise FlotillaError(
                            f"{path} exceeds the transfer limit", category=ErrorCategory.INVALID, retryable=False
                        )
        except httpx.HTTPError as exc:
            raise unanswered(what, exc) from None
        return bytes(body)

    async def path_stat(self, iid: str, path: str) -> PathStat | None:
        """What is at `path`, without following a final link; None when nothing is. A HEAD answer has no body, so
        a missing container is a missing path too: the caller that reaches `/` knows which."""
        what = f"stat {path}"
        try:
            response = await self._client.head(f"{container_path(iid)}/archive", params={"path": path})
        except httpx.HTTPError as exc:
            raise unanswered(what, exc) from None
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise error(what, response)
        return parse_path_stat(response.headers.get("X-Docker-Container-Path-Stat", ""))


def container_path(iid: str) -> str:
    return f"/containers/{quote(iid, safe='')}"


@dataclass(frozen=True)
class PathStat:
    """The daemon's `X-Docker-Container-Path-Stat`: kind and permission bits, no owner."""

    mode: int  # permission bits, with setuid, setgid and sticky
    is_dir: bool
    is_link: bool


def parse_path_stat(header: str) -> PathStat:
    try:
        raw = json.loads(base64.b64decode(header, validate=True))
        mode = int(raw["mode"])
    except (binascii.Error, ValueError, KeyError, TypeError):
        raise FlotillaError(
            "docker stat: malformed path stat", category=ErrorCategory.TRANSIENT, retryable=True
        ) from None
    bits = mode & 0o777
    bits |= 0o4000 if mode & _MODE_SETUID else 0
    bits |= 0o2000 if mode & _MODE_SETGID else 0
    bits |= 0o1000 if mode & _MODE_STICKY else 0
    return PathStat(bits, bool(mode & _MODE_DIR), bool(mode & _MODE_SYMLINK))


@dataclass(frozen=True)
class Entry:
    """One tar entry: a directory, or a file with `data`."""

    name: str
    mode: int
    uid: int
    gid: int
    data: bytes | None = None  # None: a directory


def pack(entries: Sequence[Entry]) -> bytes:
    """A tar archive of `entries`, owners and modes as given and the current time as their mtime."""
    buf = io.BytesIO()
    now = time.time()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for entry in entries:
            info = tarfile.TarInfo(entry.name)
            info.mode, info.uid, info.gid, info.mtime = entry.mode & 0o7777, entry.uid, entry.gid, now
            if entry.data is None:
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            else:
                info.size = len(entry.data)
                archive.addfile(info, io.BytesIO(entry.data))
    return buf.getvalue()


@dataclass(frozen=True)
class Member:
    """The one entry a file's archive holds: a regular file's content, or where a link points."""

    data: bytes | None
    link: str | None


def single_member(data: bytes, path: str) -> Member:
    """The entry at the top of `path`'s archive; a directory or a special file is refused."""
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            member = archive.next()
            if member is None:
                raise FlotillaError(f"{path}: empty archive", category=ErrorCategory.TRANSIENT, retryable=True)
            if member.issym():
                return Member(None, member.linkname)
            if not member.isfile():
                raise FlotillaError(f"{path} is not a regular file", category=ErrorCategory.INVALID, retryable=False)
            stream = archive.extractfile(member)
            assert stream is not None
            return Member(stream.read(), None)
    except tarfile.TarError:
        raise FlotillaError(f"{path}: malformed archive", category=ErrorCategory.TRANSIENT, retryable=True) from None


def link_target(path: str, link: str) -> str:
    """Where a link at `path` points, as an absolute path in the container."""
    return posixpath.normpath(posixpath.join(posixpath.dirname(path), link))


class Demux:
    """An exec's multiplexed output: 8-byte frame headers (stream, size) before each chunk of stdout or stderr."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._pending = bytearray()
        self.stdout = bytearray()
        self.stderr = bytearray()

    def feed(self, chunk: bytes) -> bool:
        """Take one chunk; False once the output passes the limit."""
        self._pending.extend(chunk)
        while len(self._pending) >= 8:
            stream, size = struct.unpack(">BxxxL", self._pending[:8])
            if len(self._pending) < 8 + size:
                break
            payload = bytes(self._pending[8 : 8 + size])
            del self._pending[: 8 + size]
            (self.stderr if stream == 2 else self.stdout).extend(payload)
        return len(self.stdout) + len(self.stderr) <= self._limit
