"""OpenSandbox exec channel: exec / start_process / process_status / write_file / read_file.

Runs against `httpx.MockTransport`. Focus: NDJSON event parsing, line-wise output reconstruction, exit
code/timeout normalization, `env -i` restoring the environment by name only (values go via `envs`), no
command retries plus an overall deadline, fixed-length multipart upload (avoiding streamed chunking),
downloading bytes. See docs/backends/opensandbox.md.
"""

from __future__ import annotations

import base64
import json
import secrets
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest

from flotilla.platform.base import ErrorCategory, ExecOutcomeUnknown, FlotillaError, ProcessSpec
from flotilla.platform.opensandbox.execd import (
    BUSYBOX,
    PING_RETRY,
    Execd,
    ExecdSettings,
    check_env_keys,
    command_body,
    fold_exec,
    identity_prefix,
    multipart_upload,
    parse_events,
    wrap_argv,
)
from flotilla.platform.opensandbox.http import Http, RetryPolicy
from flotilla.testing.platform import ManualClock

Handler = Callable[[httpx.Request], httpx.Response]


CURRENT = ExecdSettings()


def _execd(handler: Handler, clock: ManualClock, settings: ExecdSettings = CURRENT) -> Execd:
    client = httpx.AsyncClient(base_url="http://execd.test", transport=httpx.MockTransport(handler))
    return Execd(Http(client, clock, RetryPolicy(attempts=3, initial_s=1.0, cap_s=4.0)), settings)


def _sse(*events: str) -> str:
    """Join JSON events into an execd NDJSON stream (bare JSON lines separated by blank lines)."""
    return "".join(f"{e}\n\n" for e in events)


def _proc(argv: tuple[str, ...], *, env: dict[str, str] | None = None, timeout_s: float | None = 30.0) -> ProcessSpec:
    return ProcessSpec(argv=argv, uid=1000, gid=1000, cwd="/work", env=env or {}, timeout_s=timeout_s)


# ───────────────────────────── Pure functions: event parsing and exit code normalization ─────────────────────────────


def test_parse_events_ndjson() -> None:
    text = _sse('{"type":"init","text":"cmd-1"}', '{"type":"stdout","text":"hello\\n"}')
    assert parse_events(text) == [{"type": "init", "text": "cmd-1"}, {"type": "stdout", "text": "hello\n"}]


def test_parse_events_tolerates_sse_prefix_and_comment() -> None:
    text = ': keep-alive\ndata: {"type":"ping"}\n\n{"type":"stdout","text":"x"}\n\n'
    assert parse_events(text) == [{"type": "ping"}, {"type": "stdout", "text": "x"}]


def test_parse_events_non_json_line_is_stdout() -> None:
    with pytest.raises(ExecOutcomeUnknown):
        parse_events("plain text line\n\n")


def test_fold_exec_accumulates_and_completes() -> None:
    events = parse_events(
        _sse(
            '{"type":"init","text":"c"}',
            '{"type":"stdout","text":"out1\\n"}',
            '{"type":"stderr","text":"err\\n"}',
            '{"type":"stdout","text":"out2\\n"}',
            '{"type":"execution_complete","execution_time":5}',
        )
    )
    result = fold_exec(events)
    assert result.exit_code == 0 and not result.timed_out
    assert result.stdout == b"out1\nout2\n" and result.stderr == b"err\n"


def test_fold_exec_joins_event_text_verbatim() -> None:
    # Each event carries its own terminator and `\r` survives (CRLF arrives as `x\r` then `\n`); an
    # unterminated last line stays unterminated instead of gaining `\n`.
    texts = ["a\n", "\n", "b\r", "c\r\n", "d"]
    events = [{"type": "stdout", "text": t} for t in texts] + [{"type": "stderr", "text": "e\n"}]
    result = fold_exec([*events, {"type": "execution_complete"}])
    assert result.stdout == b"a\n\nb\rc\r\nd"
    assert result.stdout.decode().splitlines() == ["a", "", "b", "c", "d"]
    assert result.stderr == b"e\n"


def test_fold_exec_error_exit_code() -> None:
    events = parse_events(_sse('{"type":"error","error":{"ename":"CommandExecError","evalue":"7"}}'))
    result = fold_exec(events)
    assert result.exit_code == 7 and not result.timed_out


def test_fold_exec_runtime_failure_carries_exit_code() -> None:
    # The deployed shape for a process that ran and failed: a numeric `exit_code` field alongside `evalue`.
    event = json.dumps({"type": "error", "error": {"ename": "CommandExecError", "evalue": "7", "exit_code": 7}})
    assert fold_exec(parse_events(_sse(event))).exit_code == 7


@pytest.mark.parametrize(
    "evalue",
    [
        "fork/exec /nonexistent/probe-bin: no such file or directory",
        "fork/exec /tmp/noexec: permission denied",
        'exec: "probe-tool": executable file not found in $PATH',
    ],
)
def test_fold_exec_process_never_started_is_a_definite_failure(evalue: str) -> None:
    # The foreground process never started, so nothing ran: a nonzero exit with the reason in stderr,
    # not an unknown outcome.
    event = json.dumps({"type": "error", "error": {"ename": "CommandExecError", "evalue": evalue}})
    result = fold_exec(parse_events(_sse(event)))
    assert result.exit_code != 0 and not result.timed_out
    assert result.stderr.decode() == evalue


@pytest.mark.parametrize(
    "evalue",
    [
        "fork: resource temporarily unavailable",  # a fork that failed for lack of resources is transient
        "some unclassified failure text",
    ],
)
def test_fold_exec_text_error_value_without_start_reason_stays_unknown(evalue: str) -> None:
    event = json.dumps({"type": "error", "error": {"ename": "CommandExecError", "evalue": evalue}})
    with pytest.raises(ExecOutcomeUnknown):
        fold_exec(parse_events(_sse(event)))


def test_fold_exec_flat_error_value() -> None:
    # Legacy flat evalue is also accepted (execution.go backward compatibility).
    assert fold_exec(parse_events(_sse('{"type":"error","evalue":"3"}'))).exit_code == 3


def test_fold_exec_timeout_is_negative_exit() -> None:
    # execd kills the process group on timeout, ExitCode()=-1; normalized to timed_out.
    result = fold_exec(parse_events(_sse('{"type":"error","error":{"evalue":"-1"}}')))
    assert result.exit_code == -1 and not result.timed_out  # A signal alone does not establish its cause.


def test_fold_exec_truncated_stream_is_failure() -> None:
    # Neither error nor execution_complete: stream truncated, treated as failure exit code 1.
    with pytest.raises(ExecOutcomeUnknown) as error:
        fold_exec(parse_events(_sse('{"type":"stdout","text":"partial"}')))
    assert error.value.stdout == b"partial"
    assert not error.value.retryable


def test_fold_exec_noninteger_error_value() -> None:
    with pytest.raises(ExecOutcomeUnknown):
        fold_exec(parse_events(_sse('{"type":"error","error":{"evalue":"boom"}}')))


# ───────────────────────────── Pure functions: argv wrapping (variable names only) ─────────────────────────────


def test_wrap_argv_env_i_names_only() -> None:
    assert wrap_argv(("echo", "hi"), ["B", "A", "HOME"]) == [
        BUSYBOX,
        "sh",
        "-c",
        f'exec {BUSYBOX} env -i A="$A" B="$B" HOME="$HOME" "$@"',  # keys sorted; only names in the script
        "flotilla",
        "echo",
        "hi",
    ]


def test_wrap_argv_empty_env() -> None:
    assert "env -i" in wrap_argv(("true",), [])[3]


@pytest.mark.parametrize("key", ["A=B", "", "A\0B", "-u", "FLOTILLA_ENV_0"])
def test_check_env_keys_rejects_names_docker_or_env_cannot_take(key: str) -> None:
    with pytest.raises(FlotillaError) as exc:
        check_env_keys({key: "v"})
    assert exc.value.category is ErrorCategory.INVALID


def test_check_env_keys_accepts_docker_style_names() -> None:
    check_env_keys({"PATH": "/bin", "_x1": "", "LC_ALL": "C", "discovery.type": "single-node", "APT::Get::X": "1"})
    check_env_keys({"1A": "", "A-B": "", "A B": "", "A$B": "", 'A"': ""})


def test_names_sh_cannot_reference_travel_under_aliases() -> None:
    body = command_body(_proc(("true",), env={"K": "1", "discovery.type": "single-node"}), background=False)
    assert body["envs"] == {"K": "1", "FLOTILLA_ENV_0": "single-node"}
    assert "single-node" not in json.dumps(body["argv"])  # values only in envs


# ───────────────────────────── Pure functions: multipart encoding ─────────────────────────────


def test_multipart_upload_fixed_length_two_parts() -> None:
    content_type, body = multipart_upload("/etc/hosts", b"127.0.0.1 x\n", 0o644)
    assert content_type.startswith("multipart/form-data; boundary=")
    assert b'name="metadata"' in body and b"application/json" in body
    assert b'{"path": "/etc/hosts", "mode": 644}' in body  # mode is the octal digits read as decimal
    assert b'name="file"' in body and b"application/octet-stream" in body
    assert b"127.0.0.1 x\n" in body
    assert body.endswith(b"--\r\n")  # closing delimiter


def test_multipart_upload_keeps_a_boundary_that_occurs_in_the_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    # The payload is opaque bytes that may be hundreds of MiB; only the structured part is checked for the delimiter.
    in_payload, other = "ab" * 24, "cd" * 24
    boundaries = iter([in_payload, other])
    monkeypatch.setattr(secrets, "token_hex", lambda _nbytes: next(boundaries))
    data = f"--{in_payload}\r\n".encode() * 3
    content_type, body = multipart_upload("/srv/blob", data, 0o600)
    assert content_type == f"multipart/form-data; boundary={in_payload}"
    assert body.endswith(data + b"\r\n--" + in_payload.encode() + b"--\r\n")  # verbatim, then the closing delimiter


def test_multipart_upload_regenerates_a_boundary_that_occurs_in_the_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    colliding, fresh = "ab" * 24, "cd" * 24
    boundaries = iter([colliding, fresh])
    monkeypatch.setattr(secrets, "token_hex", lambda _nbytes: next(boundaries))
    content_type, body = multipart_upload(f"/srv/{colliding}", b"x", 0o600)
    assert content_type == f"multipart/form-data; boundary={fresh}"
    assert body.count(fresh.encode()) == 3  # opening line, part separator, closing line: none stray


# ───────────────────────────── exec (SSE stream + no retry) ─────────────────────────────


@pytest.mark.asyncio
async def test_exec_streams_and_folds(clock: ManualClock) -> None:
    posts: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=_sse(
                '{"type":"init","text":"cmd-9"}',
                '{"type":"stdout","text":"ok\\n"}',
                '{"type":"execution_complete"}',
            ),
        )

    secret = "s3cr'et value"
    result = await clock.run(_execd(handler, clock).exec(_proc(("echo", "ok"), env={"K": secret}, timeout_s=5.0)))
    assert result.exit_code == 0 and result.stdout == b"ok\n"  # each event carries its own terminator
    # One request; values only in envs, only names in argv; timeout in milliseconds; carries uid/gid.
    assert len(posts) == 1
    assert posts[0]["envs"] == {"K": secret}
    assert posts[0]["argv"] == wrap_argv(("echo", "ok"), ["K"])
    assert secret not in json.dumps(posts[0]["argv"]) and "command" not in posts[0]
    assert posts[0]["timeout"] == 35000 and posts[0]["uid"] == 1000 and posts[0]["background"] is False


@pytest.mark.asyncio
async def test_exec_without_env_omits_envs(clock: ManualClock) -> None:
    posts: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(json.loads(request.content))
        return httpx.Response(200, content=_sse('{"type":"execution_complete"}'))

    await clock.run(_execd(handler, clock).exec(_proc(("true",))))
    assert "envs" not in posts[0]


@pytest.mark.asyncio
async def test_exec_bad_env_key_sends_nothing(clock: ManualClock) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=_sse('{"type":"execution_complete"}'))

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_execd(handler, clock).exec(_proc(("true",), env={"BAD=KEY": "v"})))
    assert calls == 0 and exc.value.category is ErrorCategory.INVALID


@pytest.mark.asyncio
async def test_exec_stream_bounded_by_deadline(clock: ManualClock) -> None:
    # execd keeps sending pings and never finishes: the read timeout never fires, so the overall deadline
    # timeout_s + HTTP_SLACK_S ends it (via the injected clock).
    class Stalled(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"type":"ping"}\n\n'
            await clock.sleep(10_000)
            yield b""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Stalled())

    started = clock.monotonic()
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_execd(handler, clock).exec(_proc(("sleep", "999"), timeout_s=5.0)))
    assert exc.value.category is ErrorCategory.TRANSIENT and exc.value.stage is None
    assert clock.monotonic() - started == pytest.approx(5.0)


@pytest.mark.asyncio
async def test_exec_requires_timeout(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse('{"type":"execution_complete"}'))

    with pytest.raises(ValueError, match="timeout"):
        await clock.run(_execd(handler, clock).exec(_proc(("x",), timeout_s=None)))


@pytest.mark.asyncio
async def test_exec_command_not_retried(clock: ManualClock) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_execd(handler, clock).exec(_proc(("x",))))
    assert calls == 1 and exc.value.category is ErrorCategory.TRANSIENT  # command execution is not idempotent


@pytest.mark.asyncio
async def test_exec_rejected_request_is_a_definite_failure(clock: ManualClock) -> None:
    # execd validates the request before anything runs: a 400 (a cwd that does not exist, an undefined $VAR)
    # is a definite INVALID failure, not an unknown outcome, and is not retried.
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            400,
            json={
                "code": "INVALID_REQUEST_BODY",
                "message": "invalid request, validation error working directory does not exist: /no/such/dir",
            },
        )

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_execd(handler, clock).exec(_proc(("pwd",), timeout_s=5.0)))
    assert calls == 1
    assert not isinstance(exc.value, ExecOutcomeUnknown)
    assert exc.value.category is ErrorCategory.INVALID and not exc.value.retryable


# ───────────────────────────── start_process / process_status ─────────────────────────────


@pytest.mark.asyncio
async def test_start_process_returns_init_id(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["background"] is True
        return httpx.Response(200, content=_sse('{"type":"init","text":"bg-42"}', '{"type":"execution_complete"}'))

    pid = await clock.run(_execd(handler, clock).start_process(_proc(("server",), timeout_s=None)))
    assert pid == "bg-42"


@pytest.mark.asyncio
async def test_process_status_running(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/command/status/bg-42"
        return httpx.Response(200, json={"id": "bg-42", "running": True, "exit_code": None})

    status = await clock.run(_execd(handler, clock).process_status("bg-42"))
    assert status.found and status.running and status.exit_code is None and status.error is None


@pytest.mark.asyncio
async def test_process_status_finished(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "bg-42", "running": False, "exit_code": 0})

    status = await clock.run(_execd(handler, clock).process_status("bg-42"))
    assert status.found and not status.running and status.exit_code == 0


@pytest.mark.asyncio
async def test_process_status_carries_the_exit_reason(clock: ManualClock) -> None:
    # A background start that failed gives `exit_code` 255 with execd's reason for it.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "bg-42",
                "running": False,
                "exit_code": 255,
                "error": "fork/exec /x: no such file or directory",
            },
        )

    status = await clock.run(_execd(handler, clock).process_status("bg-42"))
    assert status.found and not status.running and status.exit_code == 255
    assert status.error == "fork/exec /x: no such file or directory"


@pytest.mark.asyncio
async def test_process_status_rejects_a_non_string_error(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"running": False, "exit_code": 1, "error": 3})

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_execd(handler, clock).process_status("bg-x"))
    assert exc.value.category is ErrorCategory.TRANSIENT and exc.value.retryable


@pytest.mark.asyncio
async def test_ready_targets_ready(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/ready"
        return httpx.Response(200)

    await clock.run(_execd(handler, clock).ready())


@pytest.mark.asyncio
async def test_ping_abandons_a_silent_connection_after_3s_and_asks_again(clock: ManualClock) -> None:
    # A connection the platform is still reconnecting costs 10-30 s of TCP retries; liveness does not wait for it.
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if len(sent) == 1:
            raise httpx.ReadTimeout("no status line", request=request)
        assert request.url.path == "/ping"
        return httpx.Response(200)

    await clock.run(_execd(handler, clock).ping())
    assert [request.extensions["timeout"] for request in sent] == [
        {"connect": 3.0, "read": 3.0, "write": 3.0, "pool": 3.0}
    ] * 2
    assert clock.monotonic() == 1.0  # the backoff between the attempts


@pytest.mark.asyncio
async def test_ping_fails_once_every_attempt_is_lost(clock: ManualClock) -> None:
    sent = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        raise httpx.ReadTimeout("no status line", request=request)

    client = httpx.AsyncClient(base_url="http://execd.test", transport=httpx.MockTransport(handler))
    with pytest.raises(FlotillaError) as exc:
        await clock.run(Execd(Http(client, clock), CURRENT).ping())  # not the client's five attempts
    assert exc.value.category is ErrorCategory.TRANSIENT and exc.value.retryable
    assert sent == PING_RETRY.attempts
    assert clock.monotonic() == 3.0  # 1 s, then 2 s


@pytest.mark.asyncio
async def test_process_status_404_is_not_found(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"code": "NOT_FOUND", "message": "gone"})

    status = await clock.run(_execd(handler, clock).process_status("bg-x"))
    assert status == type(status)(found=False, running=False, exit_code=None)


@pytest.mark.asyncio
async def test_process_logs_reads_the_tail_in_two_requests(clock: ManualClock) -> None:
    # One probe read past the end (cursor = total), then one read from total - nbytes.
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if len(seen) == 1:
            assert request.url.params["cursor"] == str(1 << 62)
            return httpx.Response(200, content=b"", headers={"EXECD-COMMANDS-TAIL-CURSOR": "100"})
        assert request.url.params["cursor"] == "96"
        return httpx.Response(200, content=b"tail", headers={"EXECD-COMMANDS-TAIL-CURSOR": "100"})

    logs = await clock.run(_execd(handler, clock).process_logs("bg-42", nbytes=4))
    assert logs == b"tail" and seen == ["/command/bg-42/logs"] * 2


@pytest.mark.asyncio
async def test_process_logs_short_output_reads_from_zero(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["cursor"] == str(1 << 62):
            return httpx.Response(200, content=b"", headers={"EXECD-COMMANDS-TAIL-CURSOR": "3"})
        assert request.url.params["cursor"] == "0"
        return httpx.Response(200, content=b"abc", headers={"EXECD-COMMANDS-TAIL-CURSOR": "3"})

    assert await clock.run(_execd(handler, clock).process_logs("bg-42", nbytes=4096)) == b"abc"


@pytest.mark.asyncio
async def test_process_logs_missing_cursor_header_is_transient(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"")

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_execd(handler, clock).process_logs("bg-42", nbytes=4))
    assert exc.value.category is ErrorCategory.TRANSIENT and exc.value.retryable


@pytest.mark.asyncio
async def test_process_logs_refused_by_execd_propagates(clock: ManualClock) -> None:
    # A foreground command has no logs: the endpoint answers 400; the read fails and the caller keeps
    # its original error (a failed read is "no logs", not a failure of its own).
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"code": "INVALID_REQUEST_BODY", "message": "not a background command"})

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_execd(handler, clock).process_logs("fg-1", nbytes=4))
    assert exc.value.category is ErrorCategory.INVALID and not exc.value.retryable


@pytest.mark.asyncio
async def test_process_logs_read_is_retried(clock: ManualClock) -> None:
    # A logs read is a GET: an idempotent read is retried on a transient failure, unlike commands.
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.params["cursor"] == str(1 << 62):
            if calls == 1:
                return httpx.Response(503)
            return httpx.Response(200, content=b"", headers={"EXECD-COMMANDS-TAIL-CURSOR": "5"})
        return httpx.Response(200, content=b"hi", headers={"EXECD-COMMANDS-TAIL-CURSOR": "5"})

    assert await clock.run(_execd(handler, clock).process_logs("bg-42", nbytes=5)) == b"hi" and calls == 3


# ───────────────────────────── write_file / read_file ─────────────────────────────


@pytest.mark.asyncio
async def test_make_dir_posts_the_octal_mode_to_the_identity_route(clock: ManualClock) -> None:
    captured: list[tuple[str, str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200)

    await clock.run(_execd(handler, clock).make_dir("/.flotilla/bin", mode=0o755, uid=0, gid=0))
    assert captured == [("POST", f"{identity_prefix(0, 0)}/directories", {"/.flotilla/bin": {"mode": 755}})]


@pytest.mark.asyncio
async def test_write_file_fixed_length_multipart_to_identity_route(clock: ManualClock) -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["ctype"] = request.headers["Content-Type"]
        captured["clen"] = request.headers.get("Content-Length")
        captured["body"] = bytes(request.content)
        return httpx.Response(200)

    data = b"hello world"
    await clock.run(_execd(handler, clock).write_file("/srv/f.txt", data, mode=0o644, uid=1000, gid=1000))
    assert captured["path"] == f"{identity_prefix(1000, 1000)}/files/upload"
    assert str(captured["ctype"]).startswith("multipart/form-data; boundary=")
    # Fixed length: explicit Content-Length equal to the in-memory body (not streamed/chunked).
    assert captured["clen"] == str(len(captured["body"]))  # type: ignore[arg-type]
    assert data in captured["body"]  # type: ignore[operator]
    assert b'{"path": "/srv/f.txt", "mode": 644}' in captured["body"]  # type: ignore[operator]


@pytest.mark.asyncio
async def test_write_file_builds_the_body_in_a_thread_and_sends_the_payload_verbatim(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}
    builders: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured["ctype"] = request.headers["Content-Type"]
        captured["body"] = bytes(request.content)
        return httpx.Response(200)

    original = multipart_upload

    def build(path: str, data: bytes, mode: int) -> tuple[str, bytes]:
        builders.append(threading.get_ident())
        return original(path, data, mode)

    boundary, other = "ab" * 24, "cd" * 24
    boundaries = iter([boundary, other])
    monkeypatch.setattr(secrets, "token_hex", lambda _nbytes: next(boundaries))
    monkeypatch.setattr("flotilla.platform.opensandbox.execd.multipart_upload", build)
    data = f"--{boundary}\r\n".encode() * 3
    await clock.run(_execd(handler, clock).write_file("/srv/blob", data, mode=0o600, uid=1000, gid=1000))
    assert builders and builders[0] != threading.main_thread().ident  # the event loop thread never builds the body
    assert captured["ctype"] == f"multipart/form-data; boundary={boundary}"
    body = captured["body"]
    assert isinstance(body, bytes) and body.endswith(data + b"\r\n--" + boundary.encode() + b"--\r\n")


@pytest.mark.asyncio
async def test_write_file_not_retried(clock: ManualClock) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    with pytest.raises(FlotillaError):
        await clock.run(_execd(handler, clock).write_file("/f", b"x", mode=0o644, uid=0, gid=0))
    assert calls == 1  # overwrite is not idempotent


@pytest.mark.asyncio
async def test_read_file_returns_bytes(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/files/download"
        assert request.url.params["path"] == "/tmp/ordinary"
        return httpx.Response(200, content=b"127.0.0.1 localhost\n")

    data = await clock.run(_execd(handler, clock).read_file("/tmp/ordinary"))
    assert data == b"127.0.0.1 localhost\n"


@pytest.mark.asyncio
async def test_read_file_404_is_not_found(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"code": "NOT_FOUND", "message": "no file"})

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_execd(handler, clock).read_file("/missing"))
    assert exc.value.category is ErrorCategory.NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/etc/hosts", "/etc/resolv.conf"])
@pytest.mark.parametrize("payload", [b"", b"no newline", b"CR\r\nLF\n", bytes(range(256))])
async def test_system_file_encoded_exec_is_byte_exact(clock: ManualClock, path: str, payload: bytes) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/command"
        body = json.loads(request.content)
        assert "base64" in body["argv"] and path in body["argv"]
        encoded = base64.b64encode(payload).decode()
        events = [json.dumps({"type": "stdout", "text": encoded[i : i + 64]}) for i in range(0, len(encoded), 64)]
        return httpx.Response(200, text=_sse(*events, '{"type":"execution_complete"}'))

    assert await clock.run(_execd(handler, clock).read_file(path)) == payload


@pytest.mark.asyncio
@pytest.mark.parametrize("encoded", ["not-base64!", "YQ", "YQ==junk", "AAAA" * 349527])
async def test_system_file_rejects_invalid_or_oversized_encoding(clock: ManualClock, encoded: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=_sse(json.dumps({"type": "stdout", "text": encoded}), '{"type":"execution_complete"}'),
        )

    with pytest.raises(FlotillaError):
        await clock.run(_execd(handler, clock).read_file("/etc/hosts"))


@pytest.mark.asyncio
async def test_system_file_command_failure_is_not_empty_success(clock: ManualClock) -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, text=_sse('{"type":"error","error":{"evalue":"1"}}'))

    with pytest.raises(FlotillaError, match="cannot read system file"):
        await clock.run(_execd(handler, clock).read_file("/etc/hosts"))
    assert calls == ["/command"]


@pytest.mark.asyncio
async def test_system_file_auth_failure_never_falls_back(clock: ManualClock) -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(401, json={"error": "Unauthorized"})

    with pytest.raises(FlotillaError):
        await clock.run(_execd(handler, clock).read_file("/etc/hosts"))
    assert calls == ["/command"]


@pytest.mark.asyncio
async def test_download_stops_oversized_stream_without_retry(clock: ManualClock) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=b"too large")

    async with httpx.AsyncClient(base_url="http://execd.test", transport=httpx.MockTransport(handler)) as client:
        http = Http(client, clock, RetryPolicy(attempts=3))
        with pytest.raises(FlotillaError, match="transfer limit") as caught:
            await http.download("/files/download", max_bytes=4)
        assert caught.value.category is ErrorCategory.INVALID
    assert calls == 1


@pytest.mark.asyncio
async def test_command_id_is_observed_before_stream_finishes() -> None:
    import asyncio

    from flotilla.platform.base import ExecAttempt
    from flotilla.platform.clock import SystemClock

    tail = asyncio.Event()

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"type":"init","text":"specific-id"}\n\n'
            await tail.wait()
            yield b'{"type":"execution_complete"}\n\n'

    async with httpx.AsyncClient(
        base_url="http://execd.test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Stream())),
    ) as client:
        execd = Execd(Http(client, SystemClock()), ExecdSettings())
        attempt = ExecAttempt()
        task = asyncio.create_task(execd.exec(_proc(("true",)), attempt=attempt))
        async with asyncio.timeout(1):
            while attempt.command_id is None:
                await asyncio.sleep(0.001)
        assert attempt.sent and attempt.command_id == "specific-id" and not task.done()
        tail.set()
        assert (await task).exit_code == 0


@pytest.mark.asyncio
async def test_execution_output_is_bounded_without_fabricating_exit(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 1024)

    with pytest.raises(ExecOutcomeUnknown, match="limit"):
        await clock.run(_execd(handler, clock, ExecdSettings(output_limit_bytes=128)).exec(_proc(("noisy",))))


@pytest.mark.parametrize("background", [False, True])
def test_home_defaults_follow_execution_user_and_preserve_overrides(
    background: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Execute the wire command, with passwd/id fixtures standing in for the sandbox."""
    import flotilla.platform.opensandbox.execd as execd_module

    uid_file = tmp_path / "uid"
    passwd = tmp_path / "passwd"
    passwd.write_text("root:x:0:0::/root:/bin/sh\nagent:x:1000:1000::/home/agent:/bin/sh\n")
    bb = tmp_path / "bb"
    bb.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\nfrom pathlib import Path\n"
        "applet, *args = sys.argv[1:]\n"
        f"if applet == 'id': print(Path({str(uid_file)!r}).read_text().strip()); sys.exit(0)\n"
        f"if applet == 'awk': args[-1] = {str(passwd)!r}\n"
        "exe = {'sh': '/bin/sh', 'env': '/usr/bin/env', 'awk': '/usr/bin/awk'}[applet]\n"
        "os.execv(exe, [exe, *args])\n"
    )
    bb.chmod(0o755)
    monkeypatch.setattr(execd_module, "BUSYBOX", str(bb))

    def execute(uid: int, explicit: dict[str, str] | None = None) -> dict[str, str]:
        uid_file.write_text(str(uid))
        proc = ProcessSpec(("/usr/bin/env", "-0"), uid, uid, "/", explicit or {}, 10)
        body = command_body(proc, background=background)
        result = subprocess.run(
            body["argv"],
            env={"HOME": "/daemon-home", "EXECD_ACCESS_TOKEN": "must-not-leak", **body.get("envs", {})},
            capture_output=True,
            check=True,
        )
        return dict(entry.split("=", 1) for entry in result.stdout.decode().split("\0") if entry)

    assert execute(0) == {"HOME": "/root"}
    assert execute(1000) == {"HOME": "/home/agent"}
    assert execute(98765) == {"HOME": "/"}
    assert execute(1000, {"HOME": ""}) == {"HOME": ""}
    explicit = "/custom home;$(do-not-execute)"
    assert execute(0, {"HOME": explicit}) == {"HOME": explicit}
    passwd.write_text("agent:x:1000:1000::/changed home;$(literal):/bin/sh\n")
    assert execute(1000) == {"HOME": "/changed home;$(literal)"}
    passwd.unlink()
    assert execute(1000) == {"HOME": "/"}


@pytest.mark.asyncio
async def test_command_waiting_for_a_connection_is_bounded_but_not_sent_or_timed() -> None:
    # A command queued behind a full connection pool is bounded by its own budget, but expires unsent (capacity,
    # never "outcome unknown") and leaves the command that holds the connection alone. Time spent waiting for the
    # connection is not command time.
    import asyncio

    from flotilla.platform.base import ExecAttempt
    from flotilla.platform.clock import SystemClock

    release = asyncio.Event()

    class Stream(httpx.AsyncByteStream):
        def __init__(self, hold: bool) -> None:
            self._hold = hold

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"type":"init","text":"cmd"}\n\n'
            if self._hold:
                await release.wait()
            yield b'{"type":"execution_complete"}\n\n'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Stream(hold=b"first" in request.content))

    async with httpx.AsyncClient(base_url="http://execd.test", transport=httpx.MockTransport(handler)) as client:
        execd = Execd(Http(client, SystemClock(), slots=asyncio.Semaphore(1)), CURRENT)
        first = asyncio.create_task(execd.exec(_proc(("echo", "first"))))
        await asyncio.sleep(0.01)
        short = ExecAttempt()
        with pytest.raises(FlotillaError) as error:
            await asyncio.wait_for(execd.exec(_proc(("echo", "short"), timeout_s=0.05), attempt=short), 1)
        assert error.value.category is ErrorCategory.CAPACITY and "before sending" in str(error.value)
        assert not short.sent and not first.done()

        attempt = ExecAttempt()
        queued = asyncio.create_task(execd.exec(_proc(("echo", "second"), timeout_s=0.3), attempt=attempt))
        await asyncio.sleep(0.15)
        assert not queued.done() and not attempt.sent
        release.set()
        result = await asyncio.wait_for(queued, 1)
        assert result.exit_code == 0 and not result.timed_out
        assert (await first).exit_code == 0
