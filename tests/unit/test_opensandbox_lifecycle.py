"""OpenSandbox lifecycle: create / get / list / delete / renew / put_policy.

Runs against `httpx.MockTransport`, covering pagination and `metadata` parameter encoding, idempotent
deletion, renewal bodies and status normalization. Pure compilation and HTTP retries live in
`test_opensandbox_compile.py`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
import pytest

from flotilla.core.waiting import describe
from flotilla.platform.base import ErrorCategory, FlotillaError, InstanceStatus
from flotilla.platform.opensandbox.http import Http, RetryPolicy
from flotilla.platform.opensandbox.lifecycle import (
    LIST_AT_ONCE,
    LIST_FAILURES,
    LIST_PAUSE_S,
    MESSAGE_LIMIT,
    Lifecycle,
    metadata_filter,
    parse_state,
)
from flotilla.testing.platform import ManualClock

Handler = Callable[[httpx.Request], httpx.Response]


def _lifecycle(handler: Handler, clock: ManualClock) -> Lifecycle:
    client = httpx.AsyncClient(base_url="http://os.test/v1", transport=httpx.MockTransport(handler))
    return Lifecycle(Http(client, clock, RetryPolicy(attempts=3, initial_s=1.0, cap_s=4.0)))


# ───────────────────────────── create ─────────────────────────────


@pytest.mark.asyncio
async def test_create_posts_body_and_returns_id(clock: ManualClock) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"id": "sb-1"})

    iid = await clock.run(_lifecycle(handler, clock).create({"image": {"uri": "r@sha256:x"}}, timeout=60.0))
    assert iid == "sb-1"
    assert seen == {"method": "POST", "url": "http://os.test/v1/sandboxes"}


@pytest.mark.asyncio
async def test_create_missing_id_is_transient(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": {"state": "Pending"}})

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_lifecycle(handler, clock).create({}, timeout=None))
    assert exc.value.category is ErrorCategory.TRANSIENT and exc.value.stage == "create"


@pytest.mark.asyncio
async def test_create_is_not_retried(clock: ManualClock) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    with pytest.raises(FlotillaError):
        await clock.run(_lifecycle(handler, clock).create({}, timeout=None))
    assert calls == 1  # create is not idempotent, so no retry


# ───────────────────────────── get / status normalization ─────────────────────────────


@pytest.mark.asyncio
async def test_get_parses_state(clock: ManualClock) -> None:
    item = {
        "id": "sb-2",
        "status": {"state": "Running", "reason": "Started", "message": "ok"},
        "expiresAt": "2026-01-01T00:00:00Z",
        "metadata": {"flotilla/unit": "db"},
        "podIP": "10.0.1.9",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sandboxes/sb-2"
        return httpx.Response(200, json=item)

    state = await clock.run(_lifecycle(handler, clock).get("sb-2"))
    assert state.iid == "sb-2"
    assert state.status is InstanceStatus.RUNNING
    assert state.reason == "Running: Started" and state.message is None
    assert state.labels == {"flotilla/unit": "db"}
    assert state.expires_at == datetime(2026, 1, 1, tzinfo=UTC)
    assert state.internal_address == "10.0.1.9"


@pytest.mark.parametrize("pod_ip", [None, "", "  ", 7])
def test_internal_address_is_absent_without_a_pod_ip(pod_ip: object) -> None:
    assert parse_state({"id": "x", "status": {"state": "Running"}, "podIP": pod_ip}).internal_address is None
    assert parse_state({"id": "x", "status": {"state": "Pending"}}).internal_address is None


@pytest.mark.parametrize(
    ("native", "expected"),
    [
        ("Pending", InstanceStatus.PENDING),
        ("Running", InstanceStatus.RUNNING),
        ("Stopping", InstanceStatus.TERMINAL),
        ("Terminated", InstanceStatus.TERMINAL),
        ("Failed", InstanceStatus.TERMINAL),
        ("Paused", InstanceStatus.UNKNOWN),
        ("SomethingNew", InstanceStatus.UNKNOWN),
    ],
)
def test_status_normalization(native: str, expected: InstanceStatus) -> None:
    state = parse_state({"id": "x", "status": {"state": native}})
    assert state.status is expected
    assert state.reason == (native if expected is not InstanceStatus.UNKNOWN else "Unknown")


# ───────────────────────────── delete ─────────────────────────────


@pytest.mark.asyncio
async def test_delete_treats_404_as_success(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"code": "NOT_FOUND", "message": "gone"})

    await clock.run(_lifecycle(handler, clock).delete("sb-x"))  # does not raise


@pytest.mark.asyncio
async def test_delete_reraises_other_errors(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"code": "BAD", "message": "no"})

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_lifecycle(handler, clock).delete("sb-x"))
    assert exc.value.category is ErrorCategory.INVALID


# ───────────────────────────── list (pagination + metadata encoding) ─────────────────────────────


def test_metadata_filter_joins_sorted_pairs() -> None:
    # Multiple conditions share one metadata parameter value, k=v&k=v; this is the value before
    # httpx's outer encoding.
    assert metadata_filter({"b": "2", "a": "1"}) == "a=1&b=2"


@pytest.mark.asyncio
async def test_list_paginates_and_filters(clock: ManualClock) -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.params
        seen.append({"page": p["page"], "pageSize": p["pageSize"], "metadata": p.get("metadata", "")})
        if p["page"] == "1":
            return httpx.Response(
                200,
                json={"items": [{"id": "a", "status": {"state": "Running"}}], "pagination": {"hasNextPage": True}},
            )
        return httpx.Response(
            200,
            json={"items": [{"id": "b", "status": {"state": "Pending"}}], "pagination": {"hasNextPage": False}},
        )

    states = await clock.run(_lifecycle(handler, clock).list({"flotilla/launch": "L1", "flotilla/unit": "db"}))
    assert [s.iid for s in states] == ["a", "b"]
    assert seen[0]["page"] == "1" and seen[1]["page"] == "2"
    assert seen[0]["pageSize"] == "100"
    # Multiple conditions share one metadata parameter; httpx encodes the value once more, so a single
    # server-side decode yields exactly the metadata_filter result.
    assert seen[0]["metadata"] == metadata_filter({"flotilla/launch": "L1", "flotilla/unit": "db"})


@pytest.mark.asyncio
async def test_list_dedupes_across_pages(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["page"] == "1":
            return httpx.Response(
                200,
                json={
                    "items": [{"id": "dup", "status": {"state": "Pending"}}],
                    "pagination": {"hasNextPage": True},
                },
            )
        return httpx.Response(
            200,
            json={"items": [{"id": "dup", "status": {"state": "Running"}}], "pagination": {"hasNextPage": False}},
        )

    states = await clock.run(_lifecycle(handler, clock).list({}))
    assert len(states) == 1 and states[0].iid == "dup"
    assert states[0].status is InstanceStatus.RUNNING  # the later one wins


@pytest.mark.asyncio
async def test_list_pauses_after_repeated_failures(clock: ManualClock) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, json={"code": "INTERNAL_ERROR", "message": "x"})

    lifecycle = _lifecycle(handler, clock)

    async def failing() -> float:
        """One failing listing; how many virtual seconds it took, and how many requests it sent."""
        nonlocal calls
        started, calls = clock.monotonic(), 0
        with pytest.raises(FlotillaError):
            await clock.run(lifecycle.list({}))
        return clock.monotonic() - started

    backoff = 3.0  # the HTTP layer's own retries (attempts=3, 1s then 2s)

    for _ in range(LIST_FAILURES):
        assert await failing() < LIST_PAUSE_S[0]  # no pause yet
    assert await failing() >= LIST_PAUSE_S[0]
    assert calls == 3  # the gate waits before the request; it sends nothing itself
    assert await failing() >= LIST_PAUSE_S[0] * 2  # the pause doubles while listings keep failing
    assert await failing() >= LIST_PAUSE_S[0] * 4 - backoff
    assert await failing() >= LIST_PAUSE_S[0] * 8 - backoff
    assert await failing() >= LIST_PAUSE_S[1] - backoff  # and stops at the longest pause
    assert await failing() >= LIST_PAUSE_S[1] - backoff


@pytest.mark.asyncio
async def test_list_pause_clears_after_a_success(clock: ManualClock) -> None:
    broken = True

    def handler(request: httpx.Request) -> httpx.Response:
        if broken:
            return httpx.Response(500, json={"code": "INTERNAL_ERROR", "message": "x"})
        return httpx.Response(200, json={"items": [], "pagination": {"hasNextPage": False}})

    lifecycle = _lifecycle(handler, clock)

    async def failing() -> float:
        started = clock.monotonic()
        with pytest.raises(FlotillaError):
            await clock.run(lifecycle.list({}))
        return clock.monotonic() - started

    for _ in range(LIST_FAILURES):
        await failing()
    assert await failing() >= LIST_PAUSE_S[0]
    broken = False
    assert await clock.run(lifecycle.list({})) == []
    broken = True
    for _ in range(LIST_FAILURES - 1):
        assert await failing() < LIST_PAUSE_S[0]


@pytest.mark.asyncio
async def test_list_runs_few_at_a_time(clock: ManualClock) -> None:
    release = asyncio.Event()
    live = peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await release.wait()
        live -= 1
        return httpx.Response(200, json={"items": [], "pagination": {"hasNextPage": False}})

    client = httpx.AsyncClient(base_url="http://os.test/v1", transport=httpx.MockTransport(handler))
    lifecycle = Lifecycle(Http(client, clock, RetryPolicy(attempts=1)))
    tasks = [asyncio.ensure_future(lifecycle.list({})) for _ in range(LIST_AT_ONCE * 3)]
    await asyncio.sleep(0.05)
    assert peak == LIST_AT_ONCE
    release.set()
    assert await asyncio.gather(*tasks) == [[]] * (LIST_AT_ONCE * 3)


# ───────────────────────────── renew / put_policy ─────────────────────────────


@pytest.mark.asyncio
async def test_renew_posts_iso_z_expiry(clock: ManualClock) -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        import json

        captured["body"] = json.loads(request.content)
        return httpx.Response(204)

    when = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    await clock.run(_lifecycle(handler, clock).renew("sb-9", when))
    assert captured["path"] == "/v1/sandboxes/sb-9/renew-expiration"
    assert captured["body"] == {"expiresAt": "2026-06-01T12:00:00Z"}


@pytest.mark.asyncio
async def test_put_policy_replaces_whole_policy(clock: ManualClock) -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200)

    policy = {"defaultAction": "deny", "egress": [{"action": "allow", "target": "10.0.0.5/32"}]}
    await clock.run(_lifecycle(handler, clock).put_policy("sb-7", policy, stage="wire"))
    assert captured["method"] == "PUT"
    assert captured["path"] == "/v1/sandboxes/sb-7/networkpolicy"
    assert captured["body"] == policy


def test_failure_reason_becomes_message() -> None:
    reason = "pod p startup failed: phase=Pending:\n  container sandbox terminated reason=StartError exitCode=128"
    item = {"id": "x", "status": {"state": "Failed"}, "metadata": {"flotilla/unit": "u", "failureReason": reason}}
    state = parse_state(item)
    assert (
        state.message
        == "pod p startup failed: phase=Pending: container sandbox terminated reason=StartError exitCode=128"
    )
    assert describe(state) == f"terminal / Failed / {state.message}"


def test_pending_reason_is_used_without_failure_reason() -> None:
    state = parse_state({"id": "x", "status": {"state": "Pending"}, "pendingReason": "Insufficient cpu"})
    assert state.message == "Insufficient cpu"


def test_message_is_bounded_and_absent_by_default() -> None:
    long = parse_state({"id": "x", "status": {"state": "Failed"}, "metadata": {"failureReason": "e" * 2000}})
    assert long.message is not None and len(long.message) == MESSAGE_LIMIT and long.message.endswith("...")
    assert parse_state({"id": "x", "status": {"state": "Failed"}, "metadata": {"failureReason": 7}}).message is None
    assert parse_state({"id": "x", "status": {"state": "Running"}}).message is None
