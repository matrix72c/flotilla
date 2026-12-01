"""Explicit execution and file protocols; commands are never replayed."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import math
import re
import secrets
import shlex
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import quote

from flotilla.platform.base import (
    ErrorCategory,
    ExecAttempt,
    ExecOutcomeUnknown,
    ExecResult,
    FlotillaError,
    ProcessSpec,
    ProcessStatus,
    Stage,
    refused_before_effect,
)
from flotilla.platform.execution import confirm_stopped
from flotilla.platform.opensandbox.http import Http

BUSYBOX = "/.flotilla/bin/busybox"  # static busybox written into each unit; applets sh, env, ip, chown, chmod, base64
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")  # variable names referenceable as "$K" in sh
#: Other names (Docker allows `discovery.type`) travel in `envs` under this prefix plus an index; the wrapper
#: restores the original name for `env -i`, which clears the alias.
_ENV_ALIAS = "FLOTILLA_ENV_"
_SYSTEM_FILES = frozenset({"/etc/hosts", "/etc/resolv.conf"})
_SYSTEM_FILE_LIMIT = 1024 * 1024
_SYSTEM_FILE_TIMEOUT_S = 30.0
#: Response header of `GET /command/{id}/logs`: the next read position. A byte offset in this
#: deployment; the upstream spec writes a line number, so a different backend converts here.
LOGS_CURSOR_HEADER = "EXECD-COMMANDS-TAIL-CURSOR"
#: execd serves at most one page of command logs per response.
LOGS_PAGE_BYTES = 16 * 1024 * 1024
#: A cursor no log can reach: the response body is empty and the header reports the total length.
_LOGS_END_CURSOR = 1 << 62


@dataclass(frozen=True)
class ExecdSettings:
    """Exec channel limits, from the `[runtime]` table."""

    output_limit_bytes: int = 8 * 1024 * 1024
    #: One budget for confirming that a timed-out or cancelled command stopped; `runtime.cancel_confirm_timeout_s`.
    confirm_timeout_s: float = 15.0


# Pure functions: SSE (NDJSON) parsing, exit code normalization, argv wrapping, multipart encoding


def parse_events(text: str) -> list[dict[str, Any]]:
    """Split execd's NDJSON stream into event objects. Each event is one bare JSON line, separated by blank lines.

    Non-JSON lines are rejected as an unknown outcome; SSE comments starting with `:` and `data:` prefixes are allowed.
    """
    events: list[dict[str, Any]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(":"):
            continue
        if line.startswith("data:"):
            line = line[len("data:") :].strip()
            if not line:
                continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise ExecOutcomeUnknown("execd returned malformed NDJSON") from exc
        if not isinstance(obj, dict):
            raise ExecOutcomeUnknown("execd event is not an object")
        events.append(obj)
    return events


def fold_exec(events: Sequence[Mapping[str, Any]]) -> ExecResult:
    """Accumulate stdout/stderr and normalize the exit code and timeout.

    Output is the event texts joined verbatim: each carries its own line terminator, and `\r` survives. What is
    lost is only what the transport already lost -- non-UTF-8 bytes become U+FFFD -- plus the order of the two
    output streams, which execd delivers as separate channels. Byte-exact needs beyond that must be written to
    a file and fetched with `read_file`.

    `error.evalue` (or flat `evalue`) must be an integer; success requires `execution_complete`. An error event
    reporting a foreground process that never started (`CommandExecError` without `exit_code`, with a fork/exec
    or lookup failure as the reason) is a definite failure: nonzero exit code, the reason in stderr. Any other
    missing or invalid terminal event raises ExecOutcomeUnknown with partial output. A negative exit code only
    means signal termination and cannot alone confirm a timeout; the runtime sets timed_out from the local
    deadline plus confirmed remote termination.
    """
    stdout: list[str] = []
    stderr: list[str] = []
    exit_code: int | None = None
    completed = False
    command_id = None
    invalid_error = False
    for ev in events:
        kind = ev.get("type")
        if kind == "init":
            command_id = ev.get("text")
        elif kind == "stdout":
            stdout.append(str(ev.get("text") or ""))
        elif kind == "stderr":
            stderr.append(str(ev.get("text") or ""))
        elif kind == "execution_complete":
            completed = True
        elif kind == "error":
            exit_code = _error_exit_code(ev)
            if exit_code is None:
                not_started = _not_started_reason(ev)
                if not_started is None:
                    invalid_error = True
                else:
                    stderr.append(not_started)
                    exit_code = NOT_STARTED_EXIT_CODE
    if invalid_error or (exit_code is None and not completed):
        raise ExecOutcomeUnknown(
            "execd stream has no valid terminal result",
            stdout="".join(stdout).encode(),
            stderr="".join(stderr).encode(),
            command_id=command_id,
        )
    if exit_code is None:
        exit_code = 0
    return ExecResult(
        exit_code=exit_code,
        stdout="".join(stdout).encode(),
        stderr="".join(stderr).encode(),
        timed_out=False,
    )


def _error_exit_code(event: Mapping[str, Any]) -> int | None:
    """Exit code from an `error` event: nested `error.evalue`, else flat `evalue`; non-integer means unknown outcome."""
    err = event.get("error")
    value = err.get("evalue") if isinstance(err, dict) else event.get("evalue")
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


#: Reasons a foreground process never started (Go's os/exec failures); the outcome is a definite failure.
_NOT_STARTED_REASONS = ("no such file or directory", "permission denied", "executable file not found in $PATH")
#: Exit code for a process that never started: the shell's not-found convention.
NOT_STARTED_EXIT_CODE = 127


def _not_started_reason(event: Mapping[str, Any]) -> str | None:
    """Why a foreground command never started, or None when the outcome stays unknown.

    Only `CommandExecError` without `exit_code` counts, and only these reasons: a fork that failed for lack of
    resources is transient and is reported the same way, so it keeps the unknown outcome.
    """
    err = event.get("error")
    if not isinstance(err, Mapping) or err.get("ename") != "CommandExecError" or err.get("exit_code") is not None:
        return None
    reason = err.get("evalue")
    if isinstance(reason, str) and any(why in reason for why in _NOT_STARTED_REASONS):
        return reason
    return None


def _cursor_of(headers: Mapping[str, str]) -> int:
    """Total log length: the cursor header of the out-of-range probe read (an empty body)."""
    try:
        return int(str(headers.get(LOGS_CURSOR_HEADER)))
    except (TypeError, ValueError):
        raise FlotillaError(
            "invalid command logs response (no cursor)", stage="run", category=ErrorCategory.TRANSIENT, retryable=True
        ) from None


def check_env_keys(env: Mapping[str, str]) -> None:
    """Accept the names Docker accepts: non-empty, without `=` or NUL. A leading `-` would be read as an `env`
    option, and the alias prefix is reserved."""
    bad = sorted(key for key in env if not key or "=" in key or "\0" in key or key.startswith(("-", _ENV_ALIAS)))
    if bad:
        raise FlotillaError(
            f"invalid environment variable names (empty, containing '=' or NUL, or starting with '-' or {_ENV_ALIAS}): "
            f"{bad!r}",
            stage="run",
            category=ErrorCategory.INVALID,
            retryable=False,
        )


def env_aliases(env_keys: Sequence[str]) -> dict[str, str]:
    """Request `envs` name for each key: itself if sh can reference it, else `FLOTILLA_ENV_<n>` (sorted order)."""
    others = sorted(key for key in env_keys if not _ENV_KEY.fullmatch(key))
    return {key: key for key in env_keys if _ENV_KEY.fullmatch(key)} | {
        key: f"{_ENV_ALIAS}{n}" for n, key in enumerate(others)
    }


def wrap_argv(argv: Sequence[str], env_keys: Sequence[str]) -> list[str]:
    """Wrap with `env -i` to clear the inherited env, bring back only `env_keys` by name, then exec the argv.

    Values reach sh's env via the request `envs`; sh expands `K="$K"` for `env -i`; `$0` is `flotilla`, `"$@"` the
    original argv. A name sh cannot reference is quoted and reads its value from its alias (`env_aliases`). The
    script holds only names, never values. Keys are sorted (deterministic).
    """
    aliases = sorted(env_aliases(env_keys).items())
    assigns = "".join(f'{shlex.quote(key)}="${alias}" ' for key, alias in aliases)
    command = f'exec {BUSYBOX} env -i {assigns}"$@"'
    if "HOME" not in env_keys:
        # Resolve inside the cleared environment, after execd applies uid/gid.
        # Never reuse the daemon's HOME or load a login shell. Read passwd on
        # each execution so user changes within a running sandbox take effect.
        # The intermediate shell still reads values by alias; only the final `env -i` restores the names.
        carried = "".join(f'{alias}="${alias}" ' for _, alias in aliases)
        defaults = (
            'HOME="$("$0" awk -F: -v uid="$("$0" id -u)" '
            "'$3 == uid {print $6; exit}' /etc/passwd 2>/dev/null)\"; "
            f'exec "$0" env -i HOME="${{HOME:-/}}" {assigns}"$@"'
        )
        command = f'exec {BUSYBOX} env -i {carried}{BUSYBOX} sh -c {shlex.quote(defaults)} {BUSYBOX} "$@"'
    return [BUSYBOX, "sh", "-c", command, "flotilla", *argv]


def multipart_upload(path: str, data: bytes, mode: int) -> tuple[str, bytes]:
    """Build the full multipart body for execd's two-part upload, returning (content_type, body).

    `mode` is sent as octal digits read as decimal (`0o644` -> `644`, matching execd's
    `strconv.ParseUint(itoa(mode), 8, 32)`). No owner/group: ownership comes from the identity route uid/gid. The
    body is built in memory so the caller can set `Content-Length` -- avoiding httpx's chunked streaming
    multipart (which fails through gateway proxies).
    """
    meta = json.dumps({"path": path, "mode": _octal_mode(mode)}).encode()
    dash, crlf = b"--", b"\r\n"
    boundary = secrets.token_hex(24).encode()
    # Only the structured part must not contain the delimiter; scanning an opaque payload of hundreds of MiB is
    # the whole cost of an upload.
    while boundary in meta:
        boundary = secrets.token_hex(24).encode()
    body = b"".join(
        [
            dash,
            boundary,
            crlf,
            b'Content-Disposition: form-data; name="metadata"; filename="metadata"',
            crlf,
            b"Content-Type: application/json",
            crlf,
            crlf,
            meta,
            crlf,
            dash,
            boundary,
            crlf,
            b'Content-Disposition: form-data; name="file"; filename="file"',
            crlf,
            b"Content-Type: application/octet-stream",
            crlf,
            crlf,
            data,
            crlf,
            dash,
            boundary,
            dash,
            crlf,
        ]
    )
    return f"multipart/form-data; boundary={boundary.decode()}", body


def _octal_mode(mode: int) -> int:
    """`0o644` (decimal 420) -> `644`: the permission bits' octal digits as a decimal integer (like Go `OctalMode`)."""
    return int(format(mode & 0o7777, "o"))


def identity_prefix(uid: int, gid: int) -> str:
    return f"/v1/filesystem/{uid}/{gid}"


# Execd: the exec channel of one instance


class Execd:
    """Exec, background processes, and file ops on one instance's execd. `http` targets it (via the server proxy)."""

    #: Total deadline slack (s) for command requests: foreground uses `ProcessSpec.timeout_s` + this (execd needs
    #: time to kill the group and finish SSE), background start uses it alone. Read timeouts can't bound commands --
    #: execd pings every 3 seconds, so the gap never times out.
    HTTP_SLACK_S = 30.0

    def __init__(
        self, http: Http, settings: ExecdSettings, *, command_gate: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        self._http = http
        self.settings = settings
        self._command_gate = command_gate

    async def exec(self, proc: ProcessSpec, *, attempt: ExecAttempt | None = None) -> ExecResult:
        """Foreground exec: stream SSE, normalize exit code and timeout. Not retried (commands are not idempotent)."""
        if proc.timeout_s is None:
            raise ValueError("exec requires ProcessSpec.timeout_s (only a timeout can end a foreground command)")
        attempt = attempt if attempt is not None else ExecAttempt()
        # The remote deadline is a crash fallback. The local deadline determines
        # timeout attribution, so ordinary signal exits are never called timeouts.
        remote = replace(proc, timeout_s=proc.timeout_s + self.HTTP_SLACK_S)
        body = command_body(remote, background=False)
        sent = asyncio.Event()
        work = asyncio.create_task(
            self._stream_command(
                body,
                stage="run",
                deadline_s=proc.timeout_s + 2 * self.HTTP_SLACK_S,
                attempt=attempt,
                on_send=sent.set,
            )
        )
        # One budget: it bounds the wait for a connection, then starts again when the command is sent.
        timer = asyncio.create_task(self._budget(sent, proc.timeout_s))
        try:
            await asyncio.wait({work, timer}, return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                try:
                    return fold_exec(parse_events(work.result()))
                except FlotillaError as exc:
                    if attempt.sent and exc.retryable and not refused_before_effect(exc):
                        raise ExecOutcomeUnknown("command response was lost", command_id=attempt.command_id) from None
                    raise
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            if not attempt.sent:
                raise FlotillaError(
                    "command expired before sending", stage="run", category=ErrorCategory.CAPACITY, retryable=True
                )
            stopped = await confirm_stopped(
                self._http.clock,
                attempt.command_id,
                self.interrupt,
                self.process_status,
                self.settings.confirm_timeout_s,
            )
            if not stopped:
                raise ExecOutcomeUnknown("command deadline exceeded; stop unconfirmed", command_id=attempt.command_id)
            return ExecResult(-1, b"", b"", timed_out=True)
        finally:
            work.cancel()
            timer.cancel()
            await asyncio.gather(work, timer, return_exceptions=True)

    async def _budget(self, sent: asyncio.Event, seconds: float) -> None:
        """Return once `seconds` have passed, or `seconds` after `sent` is set if that comes first.

        When the caller sees `sent` unset, the budget passed while the command was still unsent.
        """
        sleeper = asyncio.create_task(self._http.clock.sleep(seconds))
        waiter = asyncio.create_task(sent.wait())
        try:
            await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if not sent.is_set():
                return
            sleeper.cancel()
            await self._http.clock.sleep(seconds)
        finally:
            sleeper.cancel()
            waiter.cancel()
            await asyncio.gather(sleeper, waiter, return_exceptions=True)

    async def start_process(self, proc: ProcessSpec, *, attempt: ExecAttempt | None = None) -> str:
        attempt = attempt if attempt is not None else ExecAttempt()
        body = command_body(proc, background=True)
        try:
            text = await self._stream_command(body, stage="start", deadline_s=self.HTTP_SLACK_S, attempt=attempt)
            for event in parse_events(text):
                if event.get("type") == "init" and event.get("text"):
                    attempt.command_id = str(event["text"])
                    return attempt.command_id
        except FlotillaError as error:
            if not attempt.sent or not error.retryable or refused_before_effect(error):
                raise
        raise ExecOutcomeUnknown("background start outcome is unknown", command_id=attempt.command_id)

    async def ready(self) -> None:
        """`GET /ready`; raises `FlotillaError` until execd is ready to take requests.

        Readiness is this backend's own concern: the platform reports Running while the proxy route and the
        guest's execd are still coming up, and commands are never retried, so the first request to an instance
        waits behind this query. It is not part of the `Platform` contract.
        """
        await self._http.request("GET", "/ready", stage="run", idempotent=True)

    async def ping(self) -> None:
        """`GET /ping`; one liveness request. Raises `FlotillaError` when the daemon does not answer."""
        await self._http.request("GET", "/ping", stage="run", idempotent=True)

    async def interrupt(self, pid: str) -> None:
        await self._http.request("DELETE", "/command", params={"id": pid}, stage="run", idempotent=False)

    async def process_status(self, pid: str) -> ProcessStatus:
        """`GET /command/status/{id}`. A 404 from execd (record lost), or for a sandbox the platform no longer lists,
        gives `found=False`, which the core treats as `lost`. An exited process's `error` is execd's reason (start
        failure, signal, or exit status), which the core writes to the log when it observes the exit."""
        try:
            result = await self._http.request(
                "GET", f"/command/status/{quote(pid, safe='')}", stage="run", idempotent=True
            )
        except FlotillaError as exc:
            if exc.category is ErrorCategory.NOT_FOUND:
                return ProcessStatus(found=False, running=False, exit_code=None)
            raise
        if not isinstance(result, dict) or not isinstance(result.get("running"), bool):
            raise FlotillaError(
                "invalid command status response", stage="run", category=ErrorCategory.TRANSIENT, retryable=True
            )
        exit_code = result.get("exit_code")
        if exit_code is not None and type(exit_code) is not int:
            raise FlotillaError(
                "invalid command exit status", stage="run", category=ErrorCategory.TRANSIENT, retryable=True
            )
        error = result.get("error")
        if error is not None and not isinstance(error, str):
            raise FlotillaError(
                "invalid command status response", stage="run", category=ErrorCategory.TRANSIENT, retryable=True
            )
        return ProcessStatus(
            found=True,
            running=bool(result.get("running")),
            exit_code=int(exit_code) if exit_code is not None else None,
            error=error,
        )

    async def process_logs(self, pid: str, *, nbytes: int) -> bytes:
        """`GET /command/{id}/logs`: the last `nbytes` of a background command's combined output.

        The response header cursor is a byte offset, and a cursor past the end returns an empty body
        with the total length as the new cursor, so the tail is one probe read for the length plus
        one read from `total - nbytes`. One response is at most `LOGS_PAGE_BYTES`, so a tail wider
        than a page is truncated. Foreground commands have no logs: the endpoint refuses them.
        """
        path = f"/command/{quote(pid, safe='')}/logs"
        _, headers = await self._http.download_with_headers(
            path, stage="run", params={"cursor": _LOGS_END_CURSOR}, max_bytes=LOGS_PAGE_BYTES
        )
        total = _cursor_of(headers)
        body, _ = await self._http.download_with_headers(
            path, stage="run", params={"cursor": max(0, total - nbytes)}, max_bytes=LOGS_PAGE_BYTES
        )
        return body

    async def make_dir(self, path: str, *, mode: int, uid: int, gid: int) -> None:
        """`/v1/filesystem/{uid}/{gid}/directories`: `mkdir -p` as the route's identity, with the requested mode."""
        await self._http.request(
            "POST",
            f"{identity_prefix(uid, gid)}/directories",
            stage="run",
            idempotent=True,
            json={path: {"mode": _octal_mode(mode)}},
        )

    async def write_file(self, path: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        """Fixed-length multipart upload, overwriting with `O_TRUNC`. Not retried.

        `/v1/filesystem/{uid}/{gid}/files/upload`: the route's identity writes the file with the requested mode.
        """
        content_type, body = await asyncio.to_thread(multipart_upload, path, data, mode)
        await self._http.request(
            "POST",
            f"{identity_prefix(uid, gid)}/files/upload",
            stage="run",
            idempotent=False,
            content=body,
            headers={"Content-Type": content_type},
        )

    async def read_file(self, path: str) -> bytes:
        """Download ordinary files; use encoded exec for platform-managed hosts/resolver files.

        These mounted system files can fail the download transport despite being readable in
        the sandbox. Route them explicitly, never retry an authorization/download failure via
        exec. Both paths use this instance's authenticated client and the existing root file
        service identity. Base64 also stays exact where fold_exec does not: non-UTF-8 bytes
        would arrive as U+FFFD through the command stream.
        """
        if path in _SYSTEM_FILES:
            return await self._read_system_file(path)
        return await self._http.download("/files/download", stage="run", params={"path": path})

    async def _read_system_file(self, path: str) -> bytes:
        proc = ProcessSpec(
            argv=(BUSYBOX, "base64", path),
            uid=0,
            gid=0,
            cwd="/",
            env={},
            timeout_s=_SYSTEM_FILE_TIMEOUT_S,
        )
        result = await self.exec(proc)
        if result.timed_out or result.exit_code != 0:
            raise FlotillaError(
                f"cannot read system file {path} via encoded exec "
                f"(exit={result.exit_code}, timeout={result.timed_out})",
                stage="run",
                category=ErrorCategory.INVALID,
                retryable=False,
            )
        encoded = b"".join(result.stdout.split())
        if len(encoded) > 4 * ((_SYSTEM_FILE_LIMIT + 2) // 3):
            raise FlotillaError(
                "system file exceeds read limit", stage="run", category=ErrorCategory.INVALID, retryable=False
            )
        try:
            content = base64.b64decode(encoded, validate=True)
        except binascii.Error as exc:
            raise FlotillaError(
                "invalid encoded system file response", stage="run", category=ErrorCategory.INVALID, retryable=False
            ) from exc
        if len(content) > _SYSTEM_FILE_LIMIT:
            raise FlotillaError(
                "system file exceeds read limit", stage="run", category=ErrorCategory.INVALID, retryable=False
            )
        return content

    async def _stream_command(
        self,
        body: Mapping[str, Any],
        *,
        stage: Stage,
        deadline_s: float,
        attempt: ExecAttempt | None = None,
        on_send: Callable[[], None] | None = None,
    ) -> str:
        """`POST /command`, reading the whole NDJSON stream as text. Not idempotent; not retried even on errors."""
        if self._command_gate is not None:
            await self._command_gate()
        return await self._http.stream_post(
            "/command",
            json=body,
            stage=stage,
            deadline_s=deadline_s,
            attempt=attempt,
            max_bytes=self.settings.output_limit_bytes,
            on_send=on_send,
        )


def command_body(proc: ProcessSpec, *, background: bool) -> dict[str, Any]:
    """`RunCommandRequest`: the command holds only variable names, values go in `envs`; timeout is in ms.

    The wrapped command is sent as `argv`.
    """
    check_env_keys(proc.env)
    argv = wrap_argv(proc.argv, list(proc.env))
    body: dict[str, Any] = {"cwd": proc.cwd, "background": background, "uid": proc.uid, "gid": proc.gid, "argv": argv}
    if proc.env:
        aliases = env_aliases(list(proc.env))
        body["envs"] = {aliases[key]: value for key, value in proc.env.items()}
    if proc.timeout_s is not None:
        body["timeout"] = math.ceil(proc.timeout_s * 1000)
    return body
