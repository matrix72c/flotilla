"""Pure compilation and HTTP layer of the OpenSandbox backend: networkPolicy, host / pvc volumes, error mapping
and retries.

See REFERENCE.md, the OpenSandbox backend section.
"""

from __future__ import annotations

import dataclasses
import ipaddress
from collections.abc import Callable

import httpx
import pytest

from flotilla.platform.base import ErrorCategory, ExternalPolicy, FlotillaError, SharedVolume
from flotilla.platform.opensandbox.http import Http, RetryPolicy, error_fields, map_status
from flotilla.platform.opensandbox.network import NetworkSettings, compile_policy
from flotilla.platform.opensandbox.storage import StorageSettings, compile_volumes
from flotilla.testing.platform import ManualClock

NET = NetworkSettings(sandbox_cidrs=("10.0.0.0/16",), platform_cidrs=("192.168.0.0/24", "169.254.169.254/32"))
NONE = ExternalPolicy(mode="none")
ANY = ExternalPolicy(mode="any")


def _targets(policy: dict[str, object], action: str) -> list[str]:
    rules = policy["egress"]
    assert isinstance(rules, list)
    return [r["target"] for r in rules if r["action"] == action]


# ───────────────────────────── networkPolicy ─────────────────────────────


def test_none_at_create_is_deny_all() -> None:
    assert compile_policy(NONE, [], NET) == {"defaultAction": "deny", "egress": []}


def test_narrow_form_allows_only_peers() -> None:
    policy = compile_policy(NONE, ["10.0.0.7", "10.0.0.3", "10.0.0.3"], NET)
    assert policy == {
        "defaultAction": "deny",
        "egress": [{"action": "allow", "target": "10.0.0.3/32"}, {"action": "allow", "target": "10.0.0.7/32"}],
    }


def test_allowlist_hosts_and_cidrs_minus_sandbox() -> None:
    ext = ExternalPolicy(mode="allowlist", hosts=("gw.example.com",), cidrs=("10.0.0.0/8",))
    policy = compile_policy(ext, ["10.0.0.5"], NET)
    assert policy["defaultAction"] == "deny"
    assert _targets(policy, "deny") == []  # a single policy never mixes allow and deny
    allowed = _targets(policy, "allow")
    assert "10.0.0.5/32" in allowed and "gw.example.com" in allowed
    sandbox = ipaddress.ip_network("10.0.0.0/16")
    cidrs = [ipaddress.ip_network(t) for t in allowed if t[0].isdigit() and t != "10.0.0.5/32"]
    # External CIDR minus sandbox ranges: external rules cannot admit instances outside the group; the rest
    # still covers the remainder of 10/8.
    assert all(not n.overlaps(sandbox) for n in cidrs)
    assert sum(n.num_addresses for n in cidrs) == 2**24 - 2**16


def test_allowlist_rejects_any_internet_form() -> None:
    with pytest.raises(FlotillaError) as exc:
        compile_policy(ExternalPolicy(mode="allowlist", cidrs=("0.0.0.0/0",)), [], NET)
    assert exc.value.category is ErrorCategory.INVALID and "any" in str(exc.value)


def test_any_form_denies_sandbox_minus_peers_and_platform() -> None:
    policy = compile_policy(ANY, ["10.0.1.1"], NET)
    assert policy["defaultAction"] == "allow"
    assert _targets(policy, "allow") == []
    denied = [ipaddress.ip_network(t) for t in _targets(policy, "deny")]
    peer = ipaddress.ip_address("10.0.1.1")
    assert not any(peer in n for n in denied)  # peer carved out
    assert any(ipaddress.ip_address("10.0.1.2") in n for n in denied)  # all other sandbox addresses denied
    assert any(ipaddress.ip_address("169.254.169.254") in n for n in denied)
    assert any(ipaddress.ip_address("192.168.0.9") in n for n in denied)
    sandbox_part = sum(n.num_addresses for n in denied if n.overlaps(ipaddress.ip_network("10.0.0.0/16")))
    assert sandbox_part == 2**16 - 1


def test_any_at_create_denies_whole_sandbox_range() -> None:
    policy = compile_policy(ANY, [], NET)
    assert "10.0.0.0/16" in _targets(policy, "deny")


def test_any_requires_platform_cidrs() -> None:
    with pytest.raises(FlotillaError):
        compile_policy(ANY, [], NetworkSettings(sandbox_cidrs=("10.0.0.0/16",)))


def test_rule_limit_enforced_at_compile_time() -> None:
    small = NetworkSettings(sandbox_cidrs=("10.0.0.0/16",), platform_cidrs=("192.168.0.0/24",), max_rules=5)
    peers = [f"10.0.{i}.{i}" for i in range(1, 10)]
    with pytest.raises(FlotillaError) as exc:
        compile_policy(ANY, peers, small)
    assert exc.value.category is ErrorCategory.INVALID
    # The documented estimate: a /16 range with 10 members (9 peers) is far below the default limit.
    assert len(compile_policy(ANY, peers, NET)["egress"]) < 200


def test_sandbox_targets_keep_external_ip_semantics_and_deduplicate_peers() -> None:
    settings = NetworkSettings(link="sandbox", sandbox_cidrs=("10.0.0.0/16",))
    ext = ExternalPolicy(mode="allowlist", hosts=("model.example.com",), cidrs=("10.0.0.9/32",))
    assert compile_policy(ext, ["sb-b", "sb-a", "sb-b"], settings) == {
        "defaultAction": "deny",
        "egress": [
            {"action": "allow", "target": "sandbox:sb-a"},
            {"action": "allow", "target": "sandbox:sb-b"},
            {"action": "allow", "target": "model.example.com"},
            {"action": "allow", "target": "10.0.0.9/32"},
        ],
    }
    assert compile_policy(NONE, [], settings) == {"defaultAction": "deny", "egress": []}


@pytest.mark.parametrize("peer", ["any", "project", "sandbox:sb-a", "10.0.0.1", "*", "", "sb/a"])
def test_sandbox_targets_reject_non_exact_ids(peer: str) -> None:
    with pytest.raises(FlotillaError, match="requires concrete instance IDs"):
        compile_policy(NONE, [peer], NetworkSettings(link="sandbox"))


def test_sandbox_link_cannot_silently_relax_isolation_or_rule_limit() -> None:
    with pytest.raises(FlotillaError, match="external = any"):
        compile_policy(ANY, ["sb-a"], NetworkSettings(link="sandbox"))
    with pytest.raises(FlotillaError, match="networkPolicy rule count 2 exceeds the deployment limit 1"):
        compile_policy(NONE, ["sb-a", "sb-b"], NetworkSettings(link="sandbox", max_rules=1))


# ───────────────────────────── host / pvc volumes (section 6) ─────────────────────────────

VOLS = [
    SharedVolume(key="share/releases/r1", mount_path="/.flotilla", read_only=True),
    SharedVolume(key="launches/L/t/static", mount_path="/srv", read_only=False),
    SharedVolume(key="", mount_path="/flotilla-root", read_only=False),
]


def test_host_volumes_compile_in_order() -> None:
    host = {"path": "/mnt/shared"}
    assert StorageSettings(host_path="/mnt/shared").compile(VOLS) == [
        {"name": "v0", "host": host, "mountPath": "/.flotilla", "readOnly": True, "subPath": "share/releases/r1"},
        {"name": "v1", "host": host, "mountPath": "/srv", "readOnly": False, "subPath": "launches/L/t/static"},
        {"name": "v2", "host": host, "mountPath": "/flotilla-root", "readOnly": False},
    ]


def test_pvc_volumes_prefix_root_subpath() -> None:
    # One volume per reference with unique names; upstream merges the same claim into one pod volume, and
    # readOnly applies per mount.
    pvc = {"claimName": "shared-root", "createIfNotExists": False}
    settings = StorageSettings(volumes="pvc", claim_name="shared-root", root_subpath="opt/flotilla")
    assert settings.compile(VOLS) == [
        {
            "name": "v0",
            "pvc": pvc,
            "mountPath": "/.flotilla",
            "readOnly": True,
            "subPath": "opt/flotilla/share/releases/r1",
        },
        {
            "name": "v1",
            "pvc": pvc,
            "mountPath": "/srv",
            "readOnly": False,
            "subPath": "opt/flotilla/launches/L/t/static",
        },
        # A storage sandbox: the shared root itself, not the claim root.
        {"name": "v2", "pvc": pvc, "mountPath": "/flotilla-root", "readOnly": False, "subPath": "opt/flotilla"},
    ]


def test_pvc_volumes_at_claim_root() -> None:
    out = StorageSettings(volumes="pvc", claim_name="shared-root").compile(VOLS)
    assert [v.get("subPath") for v in out] == ["share/releases/r1", "launches/L/t/static", None]


def test_volume_ownership_is_declared_only_for_a_mount_with_one_writer() -> None:
    work = StorageSettings(host_path="/mnt/shared")
    owned = SharedVolume(key="launches/L/t/data", mount_path="/srv", read_only=False, writers=frozenset({(33, 33)}))
    plain = SharedVolume(key="launches/L/t/conf", mount_path="/etc/conf", read_only=True)
    assert compile_volumes([owned, plain], work) == [
        {
            "name": "v0",
            "host": {"path": "/mnt/shared"},
            "mountPath": "/srv",
            "readOnly": False,
            "subPath": "launches/L/t/data",
        },
        {
            "name": "v1",
            "host": {"path": "/mnt/shared"},
            "mountPath": "/etc/conf",
            "readOnly": True,
            "subPath": "launches/L/t/conf",
        },
    ]
    (entry, _) = compile_volumes([owned, plain], work, ownership=True)
    assert entry["uid"] == 33 and entry["gid"] == 33 and entry["mode"] == "0755"
    shared = dataclasses.replace(owned, writers=frozenset({(33, 33), (44, 44)}))
    assert "uid" not in compile_volumes([shared], work, ownership=True)[0]  # several writers: no one owner


@pytest.mark.parametrize(
    "vol",
    [
        SharedVolume(key="a/../b", mount_path="/x", read_only=True),
        SharedVolume(key="a", mount_path="rel", read_only=True),
    ],
)
@pytest.mark.parametrize(
    "settings",
    [StorageSettings(host_path="/mnt"), StorageSettings(volumes="pvc", claim_name="c")],
    ids=["host", "pvc"],
)
def test_volume_keys_and_mount_paths_are_checked_per_entry(settings: StorageSettings, vol: SharedVolume) -> None:
    with pytest.raises(ValueError):
        settings.compile([vol])


# ───────────────────────────── Storage settings (section 6) ─────────────────────────────


def test_storage_settings_compiles_host_volumes() -> None:
    vol = SharedVolume(key="k", mount_path="/m", read_only=True)
    settings = StorageSettings(host_path="/mnt")
    assert settings.compile([vol])[0]["host"] == {"path": "/mnt"}
    assert settings.root == "host:/mnt"


def test_storage_settings_compiles_pvc_volumes() -> None:
    vol = SharedVolume(key="k", mount_path="/m", read_only=True)
    settings = StorageSettings(volumes="pvc", claim_name="data", root_subpath="opt/f")
    (entry,) = settings.compile([vol])
    assert entry["pvc"] == {"claimName": "data", "createIfNotExists": False}
    assert entry["subPath"] == "opt/f/k"
    assert settings.root == "pvc:data/opt/f"
    assert StorageSettings(volumes="pvc", claim_name="data").root == "pvc:data"


# ───────────────────────────── HTTP ─────────────────────────────


@pytest.mark.parametrize(
    ("body", "fields"),
    [
        ({"code": "QUOTA_EXCEEDED", "message": "quota"}, ("QUOTA_EXCEEDED", "quota")),  # upstream: flat
        ({"detail": {"code": "QUOTA_EXCEEDED", "message": "quota"}}, ("QUOTA_EXCEEDED", "quota")),  # FastAPI: wrapped
        ({"detail": "Not Found"}, (None, "Not Found")),  # FastAPI default string detail
        ({"detail": [{"loc": ["body"], "msg": "x"}]}, (None, None)),  # 422 validation error: don't guess
        ({"code": 3, "message": ""}, (None, None)),  # non-string / empty string not treated as a field
        (["not", "a", "mapping"], (None, None)),
        (None, (None, None)),
    ],
)
def test_error_fields_accepts_flat_and_wrapped(body: object, fields: tuple[str | None, str | None]) -> None:
    assert error_fields(body) == fields


@pytest.mark.parametrize(
    ("status", "code", "category", "retryable"),
    [
        (429, None, ErrorCategory.RATE_LIMITED, True),
        (429, "TOO_MANY_REQUESTS", ErrorCategory.RATE_LIMITED, True),
        (429, "QUOTA_EXCEEDED", ErrorCategory.CAPACITY, False),
        (403, "QUOTA_EXCEEDED", ErrorCategory.INVALID, False),
        (403, "FORBIDDEN", ErrorCategory.INVALID, False),
        (401, None, ErrorCategory.INVALID, False),
        (400, None, ErrorCategory.INVALID, False),
        (413, None, ErrorCategory.INVALID, False),
        (404, None, ErrorCategory.NOT_FOUND, False),
        (500, None, ErrorCategory.TRANSIENT, True),
        (503, None, ErrorCategory.TRANSIENT, True),
    ],
)
def test_map_status(status: int, code: str | None, category: ErrorCategory, retryable: bool) -> None:
    assert map_status(status, code) == (category, retryable)


@pytest.mark.parametrize(
    "message",
    [
        "error chmoding file /tmp/f: permission denied",
        "error moving file: file already exists",
        "error removing file /tmp/d: is a directory",
        "failed to lookup user 4242: user: unknown user 4242",
        "failed to lookup group 4242: group: unknown group 4242",
    ],
)
def test_map_status_a_500_naming_a_definite_refusal_is_invalid(message: str) -> None:
    # The file routes answer 500 with the reason only in the message; these are refusals, not transient faults.
    assert map_status(500, "RUNTIME_ERROR", message) == (ErrorCategory.INVALID, False)


@pytest.mark.parametrize("message", [None, "internal error", "something broke"])
def test_map_status_a_500_without_a_refusal_stays_transient(message: str | None) -> None:
    assert map_status(500, None, message) == (ErrorCategory.TRANSIENT, True)


def _http(handler: Callable[[httpx.Request], httpx.Response], clock: ManualClock) -> Http:
    client = httpx.AsyncClient(base_url="http://os.test/v1", transport=httpx.MockTransport(handler))
    return Http(client, clock, RetryPolicy(attempts=4, initial_s=1.0, cap_s=4.0))


@pytest.mark.asyncio
async def test_idempotent_request_retries_transient_then_succeeds(clock: ManualClock) -> None:
    calls: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(clock.monotonic())
        if len(calls) < 3:
            return httpx.Response(503, json={"code": "UNAVAILABLE", "message": "busy"})
        return httpx.Response(200, json={"ok": True})

    http = _http(handler, clock)
    assert await clock.run(http.request("GET", "/sandboxes/x", idempotent=True)) == {"ok": True}
    assert calls == [0.0, 1.0, 3.0]  # exponential backoff: 1s, 2s


@pytest.mark.asyncio
async def test_retry_after_is_honoured(clock: ManualClock) -> None:
    calls: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(clock.monotonic())
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(204)

    assert await clock.run(_http(handler, clock).request("DELETE", "/x", idempotent=True)) is None
    assert calls == [0.0, 7.0]


@pytest.mark.asyncio
async def test_non_idempotent_request_is_not_retried(clock: ManualClock) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_http(handler, clock).request("POST", "/sandboxes", idempotent=False))
    assert calls == 1 and exc.value.category is ErrorCategory.TRANSIENT and exc.value.stage is None


@pytest.mark.asyncio
async def test_rate_limit_retries_a_non_idempotent_request(clock: ManualClock) -> None:
    # A 429 refused the request before any effect, so even create retries instead of failing the trial.
    calls: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(clock.monotonic())
        if len(calls) < 3:
            return httpx.Response(429, json={"code": "TOO_MANY_REQUESTS"})
        return httpx.Response(200, json={"id": "sb-1"})

    result = await clock.run(_http(handler, clock).request("POST", "/sandboxes", idempotent=False))
    assert result == {"id": "sb-1"} and calls == [0.0, 1.0, 3.0]


@pytest.mark.asyncio
async def test_definite_error_is_not_retried(clock: ManualClock) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(404, json={"code": "NOT_FOUND", "message": "no such sandbox"})

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_http(handler, clock).request("GET", "/sandboxes/x", idempotent=True))
    assert calls == 1 and exc.value.category is ErrorCategory.NOT_FOUND
    assert "no such sandbox" not in str(exc.value)


@pytest.mark.asyncio
async def test_a_500_naming_a_refusal_is_not_retried_even_when_idempotent(clock: ManualClock) -> None:
    # A file route's 500 "permission denied" would otherwise be retried to the same refusal; the message
    # classifies it, but the raw body still never enters the raised message.
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, json={"code": "RUNTIME_ERROR", "message": "error accessing file: permission denied"})

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_http(handler, clock).request("GET", "/files/download", idempotent=True))
    assert calls == 1 and exc.value.category is ErrorCategory.INVALID and not exc.value.retryable
    assert "permission denied" not in str(exc.value)


@pytest.mark.asyncio
async def test_connection_error_is_transient_and_exhausts(clock: ManualClock) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("refused")

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_http(handler, clock).request("GET", "/x", idempotent=True))
    assert calls == 4 and exc.value.category is ErrorCategory.TRANSIENT and exc.value.retryable


@pytest.mark.asyncio
async def test_credentials_never_in_error_message(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": "UNAUTHORIZED", "message": "bad key"})

    client = httpx.AsyncClient(
        base_url="http://os.test/v1",
        transport=httpx.MockTransport(handler),
        headers={"OPEN-SANDBOX-API-KEY": "ak:SECRET"},
    )
    with pytest.raises(FlotillaError) as exc:
        await clock.run(Http(client, clock).request("GET", "/sandboxes", idempotent=True))
    assert "SECRET" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("idempotent", [False, True])
async def test_quota_refusal_is_capacity_and_is_never_retried(clock: ManualClock, idempotent: bool) -> None:
    # The manual documents a quota refusal as 429 + QUOTA_EXCEEDED: a capacity limit, not a rate limit
    # to back off from, so even an idempotent request is not retried inside the transport.
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, json={"detail": {"code": "QUOTA_EXCEEDED", "message": "project quota"}})

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_http(handler, clock).request("POST", "/sandboxes", idempotent=idempotent))
    assert exc.value.category is ErrorCategory.CAPACITY and not exc.value.retryable
    assert calls == 1
    assert "QUOTA_EXCEEDED" in str(exc.value) and "project quota" not in str(exc.value)


@pytest.mark.asyncio
async def test_non_json_error_body_falls_back_to_text(clock: ManualClock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    with pytest.raises(FlotillaError) as exc:
        await clock.run(_http(handler, clock).request("POST", "/x", idempotent=False))
    assert exc.value.category is ErrorCategory.TRANSIENT and "bad gateway" not in str(exc.value)


def test_host_path_is_passed_through_verbatim() -> None:
    # A platform identifier (e.g. a user-scoped storage domain) is opaque to Flotilla.
    vol = SharedVolume(key="releases/r1", mount_path="/m", read_only=True)
    settings = StorageSettings(host_path="@user:alice")
    assert settings.compile([vol]) == [
        {"name": "v0", "host": {"path": "@user:alice"}, "mountPath": "/m", "readOnly": True, "subPath": "releases/r1"}
    ]
    assert settings.root == "host:@user:alice"


def test_input_volumes_compile_against_their_named_root() -> None:
    work = StorageSettings(host_path="@user")
    inputs = {
        "datasets": StorageSettings(host_path="@user:owner", root_subpath="datasets"),
        "runtimes": StorageSettings(host_path="@user:other"),
    }
    volumes = [
        SharedVolume(key="share/releases/r1", mount_path="/.flotilla", read_only=True),
        SharedVolume(key="r1/tasks/a", mount_path="/task", read_only=True, root="datasets"),
        SharedVolume(key="node/abc", mount_path="/opt/node", read_only=True, root="runtimes"),
        SharedVolume(key="launches/L/t/static", mount_path="/srv", read_only=False),
    ]
    out = compile_volumes(volumes, work, inputs)
    assert [(v["name"], v["host"]["path"], v["subPath"]) for v in out] == [
        ("v0", "@user", "share/releases/r1"),
        ("v1", "@user:owner", "datasets/r1/tasks/a"),
        ("v2", "@user:other", "node/abc"),
        ("v3", "@user", "launches/L/t/static"),
    ]
    # Work-root volumes compile exactly as without inputs.
    work_only = [volumes[0], volumes[3]]
    assert compile_volumes(work_only, work) == work.compile(work_only)
    with pytest.raises(ValueError, match="unconfigured storage root"):
        compile_volumes(volumes, work, {"datasets": inputs["datasets"]})


def test_input_volumes_must_be_read_only() -> None:
    with pytest.raises(ValueError, match="read-only"):
        SharedVolume(key="releases/r1", mount_path="/m", read_only=False, root="datasets")


def test_host_root_subpath_scopes_every_mount_including_the_storage_sandbox_root() -> None:
    # A platform may authorize only a shared subdirectory: every mount, including a storage sandbox's root
    # mount (key ""), must stay inside it.
    settings = StorageSettings(host_path="@user:owner", root_subpath="voyager-inputs")
    volumes = [
        SharedVolume(key="releases/r1", mount_path="/task", read_only=True),
        SharedVolume(key="", mount_path="/flotilla-input", read_only=True),
    ]
    assert [v["subPath"] for v in settings.compile(volumes)] == ["voyager-inputs/releases/r1", "voyager-inputs"]
    assert settings.root == "host:@user:owner/voyager-inputs"
