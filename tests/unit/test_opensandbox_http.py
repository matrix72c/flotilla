"""Execd HTTP transport: the `phases=` marks its end log carries, and the proxy's missing-route answer.

httpcore reports transport milestones only to the request's `trace` extension; the end log of a request with
`status=None` uses them to say whether it was still queued for a connection, connecting, or waiting for the status
line of a request already sent. The marks are simulated here because `httpx.MockTransport` bypasses httpcore.

The platform proxy answers a sandbox it holds no route for with a plain-text 404, which is neither execd's JSON 404
nor its `404 page not found`: one detail read rebuilds the route and the request is sent again.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

import httpx
import pytest

from flotilla.platform.base import (
    ErrorCategory,
    ExecAttempt,
    FlotillaError,
    RouteMissing,
    Stage,
    refused_before_effect,
)
from flotilla.platform.opensandbox.http import Http
from flotilla.testing.platform import ManualClock

PREFIX = "/sandboxes/sbx/proxy/44772"
ROUTE_MISSING = httpx.Response(404, text="sandbox route not found")
Rebuild = Callable[[], Awaitable[object]]
MARKS_BEFORE_STATUS = (
    "connection.connect_tcp.started",
    "connection.connect_tcp.complete",
    "http11.send_request_headers.complete",
    "http11.receive_response_headers.started",
)
STATUS = "http11.receive_response_headers.complete"


def _http(handler: httpx.AsyncBaseTransport, clock: ManualClock) -> Http:
    return Http(httpx.AsyncClient(base_url="http://execd.test", transport=handler), clock, prefix=PREFIX)


def _end_log(caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    (record,) = [record for record in caplog.records if "execd request end" in record.getMessage()]
    return record


@pytest.mark.asyncio
async def test_end_log_says_a_sent_request_was_waiting_for_the_status_line(
    clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        trace = request.extensions["trace"]
        for name in MARKS_BEFORE_STATUS:
            await trace(name, {})
            await clock.advance(0.25)
        raise httpx.ReadTimeout("no status line", request=request)

    caplog.set_level(logging.DEBUG, logger="flotilla.platform.opensandbox.http")
    with pytest.raises(FlotillaError):
        await _http(httpx.MockTransport(handler), clock).stream_post("/command", json={}, stage="run", deadline_s=10)
    record = _end_log(caplog)
    assert record.levelno == logging.WARNING
    message = record.getMessage()
    assert "status=None" in message
    assert "phases=connect@0.000 connected@0.250 sent@0.500 status_wait@0.750" in message
    assert " status@" not in message


@pytest.mark.asyncio
async def test_end_log_says_when_no_connection_was_assigned(
    clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("no route", request=request)

    caplog.set_level(logging.DEBUG, logger="flotilla.platform.opensandbox.http")
    with pytest.raises(FlotillaError):
        await _http(httpx.MockTransport(handler), clock).stream_post("/command", json={}, stage="run", deadline_s=10)
    message = _end_log(caplog).getMessage()
    assert "status=None" in message
    assert "phases=none" in message


@pytest.mark.asyncio
async def test_end_log_marks_a_request_that_got_its_status_line(
    clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        trace = request.extensions["trace"]
        for name in (*MARKS_BEFORE_STATUS, STATUS):
            await trace(name, {})
            await clock.advance(0.25)
        return httpx.Response(200, content=b'{"type":"execution_complete"}\n')

    caplog.set_level(logging.DEBUG, logger="flotilla.platform.opensandbox.http")
    text = await _http(httpx.MockTransport(handler), clock).stream_post("/command", json={}, stage="run", deadline_s=10)
    assert text == '{"type":"execution_complete"}\n'
    record = _end_log(caplog)
    assert record.levelno == logging.DEBUG
    message = record.getMessage()
    assert "status=200" in message
    assert "phases=connect@0.000 connected@0.250 sent@0.500 status_wait@0.750 status@1.000" in message


# ───────────────────────────── the proxy's missing-route answer ─────────────────────────────


def _routed(client: httpx.AsyncClient, clock: ManualClock, rebuild: Rebuild) -> Http:
    return Http(client, clock, prefix=PREFIX, route_rebuild=rebuild)


def _client(handler: httpx.AsyncBaseTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="http://execd.test", transport=handler)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(404, text="sandbox route not found"),
        httpx.Response(404, text="sandbox route not found\n"),
        httpx.Response(404, text="404 page not found"),  # execd's unknown route
        httpx.Response(404, json={"code": "INVALID_REQUEST_BODY", "message": "command not found: c-1"}),
        httpx.Response(409, text="sandbox route not active"),
        httpx.Response(500, text="sandbox route not found"),
    ],
)
def test_only_the_proxied_route_answer_is_a_missing_route(response: httpx.Response) -> None:
    error = Http.error(response, stage="run", method="GET", path=PREFIX + "/command/status/c-1")
    if response.text.strip() == "sandbox route not found" and response.status_code == 404:
        assert type(error) is RouteMissing
        assert error.category is ErrorCategory.TRANSIENT and error.retryable and refused_before_effect(error)
        assert str(error) == "GET " + PREFIX + "/command/status/c-1: HTTP 404 (sandbox route not found)"
    else:
        assert type(error) is FlotillaError


@pytest.mark.asyncio
async def test_missing_route_is_rebuilt_once_and_the_request_sent_again_at_once(clock: ManualClock) -> None:
    paths: list[str] = []
    rebuilds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if len(paths) == 1:
            return ROUTE_MISSING
        return httpx.Response(200, json={"running": True, "exit_code": None})

    async def rebuild() -> None:
        nonlocal rebuilds
        rebuilds += 1

    async with _client(httpx.MockTransport(handler)) as client:
        http = _routed(client, clock, rebuild)

        async def request() -> None:
            nonlocal paths
            result = await http.request("GET", "/command/status/c-1", stage="run", idempotent=True)
            assert result == {"running": True, "exit_code": None}

        await clock.run(request())
    assert paths == [PREFIX + "/command/status/c-1"] * 2 and rebuilds == 1
    assert clock.monotonic() == 0.0  # sent again immediately: the resend is no backoff retry


@pytest.mark.asyncio
async def test_route_still_missing_after_the_rebuild(clock: ManualClock) -> None:
    # One rebuild per request. A command then fails as the proxy's refusal; an idempotent request keeps retrying
    # like any transient failure.
    calls = 0
    rebuilds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return ROUTE_MISSING

    async def rebuild() -> None:
        nonlocal rebuilds
        rebuilds += 1

    http = _routed(_client(httpx.MockTransport(handler)), clock, rebuild)
    with pytest.raises(RouteMissing) as error:
        await clock.run(http.stream_post("/command", json={}, stage="start", deadline_s=10))
    assert calls == 2 and rebuilds == 1 and error.value.stage == "start"
    with pytest.raises(RouteMissing):
        await clock.run(http.request("GET", "/command/status/c-1", stage="run", idempotent=True))
    await http.client.aclose()
    assert calls == 7 and rebuilds == 2  # the resend counts as one of the retry policy's attempts
    assert clock.monotonic() == pytest.approx(0.5 + 1.0 + 2.0)  # the backoff of the three retried attempts


def _detail_failure(category: ErrorCategory) -> Rebuild:
    async def rebuild() -> None:
        raise FlotillaError(
            f"GET /sandboxes/sbx: HTTP {404 if category is ErrorCategory.NOT_FOUND else 503}",
            stage="run",
            category=category,
            retryable=category is not ErrorCategory.NOT_FOUND,
        )

    return rebuild


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["start", "run"])
async def test_rebuild_that_finds_no_sandbox_is_not_found(clock: ManualClock, stage: Stage) -> None:
    # A deleted sandbox gets the proxy's missing-route answer too; the detail read keeps it `not_found`, as a
    # proxied 404 used to be read, with the request's own stage.
    http = _routed(
        _client(httpx.MockTransport(lambda r: ROUTE_MISSING)), clock, _detail_failure(ErrorCategory.NOT_FOUND)
    )
    with pytest.raises(FlotillaError) as error:
        await clock.run(http.stream_post("/command", json={}, stage=stage, deadline_s=10))
    await http.client.aclose()
    assert type(error.value) is FlotillaError
    assert error.value.category is ErrorCategory.NOT_FOUND and not error.value.retryable and error.value.stage == stage
    assert (
        str(error.value)
        == f"POST {PREFIX}/command: HTTP 404 (sandbox route not found): the platform no longer lists the sandbox"
    )


@pytest.mark.asyncio
async def test_failed_rebuild_is_reported_with_the_request_stage(clock: ManualClock) -> None:
    http = _routed(
        _client(httpx.MockTransport(lambda r: ROUTE_MISSING)), clock, _detail_failure(ErrorCategory.TRANSIENT)
    )
    with pytest.raises(FlotillaError) as error:
        await clock.run(http.stream_post("/command", json={}, stage="start", deadline_s=10))
    await http.client.aclose()
    assert error.value.category is ErrorCategory.TRANSIENT and error.value.stage == "start"
    assert (
        str(error.value) == f"POST {PREFIX}/command: HTTP 404 (sandbox route not found): GET /sandboxes/sbx: HTTP 503"
    )


@pytest.mark.asyncio
async def test_missing_route_without_a_rebuild_is_reported_at_once(clock: ManualClock) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return ROUTE_MISSING

    attempt = ExecAttempt()
    with pytest.raises(RouteMissing):
        await clock.run(
            _http(httpx.MockTransport(handler), clock).stream_post(
                "/command", json={}, stage="run", deadline_s=10, attempt=attempt
            )
        )
    assert calls == 1 and attempt.sent
