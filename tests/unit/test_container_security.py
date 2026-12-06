"""Compose cap_drop, security_opt, group_add, ulimits and pids_limit: parsing, admission, wire format, verification."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import httpx
import pytest

from flotilla.compose.normalize import normalize
from flotilla.core.admission import admission_errors
from flotilla.models.plan import Upload
from flotilla.platform.base import (
    SECURITY_OPTIONS,
    Capabilities,
    ErrorCategory,
    FlotillaError,
    InstanceStatus,
    SecurityOptions,
    no_combination_limits,
)
from flotilla.platform.opensandbox.filesystem import SECURITY_EXTENSIONS, FilesystemSettings, security_extensions
from flotilla.platform.opensandbox.privileged import combination_errors
from flotilla.testing.planning import plan_project
from tests.unit.test_opensandbox_platform import _create_body, _platform, _spec

INTERNAL = FilesystemSettings("sandbox-system-v1")


def _service(**fields: Any) -> dict[str, Any]:
    return {"services": {"main": {"image": "r.io/app", **fields}}}


def _rejected(raw: dict[str, Any]) -> list[str]:
    return [f.path for f in normalize(raw).findings if f.kind == "reject"]


def _options(**fields: Any) -> SecurityOptions:
    project = normalize(_service(**fields))
    assert not project.rejected, project.findings
    return project.services["main"].security


def test_every_field_maps_to_a_neutral_option() -> None:
    options = _options(
        cap_drop=["ALL"],
        cap_add=["cap_net_bind_service"],
        security_opt=["no-new-privileges:true", "seccomp=unconfined"],
        group_add=["999", 4242, "999"],
        ulimits={"nofile": {"soft": 65535, "hard": 65535}, "nproc": 8192},
        pids_limit=4096,
    )
    assert options == SecurityOptions(
        cap_drop=frozenset({"ALL"}),
        cap_add=frozenset({"NET_BIND_SERVICE"}),
        no_new_privileges=True,
        seccomp_unconfined=True,
        group_add=(999, 4242),
        ulimits={"nofile": 65535, "nproc": 8192},
        pids_limit=4096,
    )


def test_undeclared_and_unlimited_values_declare_nothing() -> None:
    assert not _options().options
    assert not _options(pids_limit=-1, security_opt=["no-new-privileges=false"], cap_drop=[]).options


@pytest.mark.parametrize(
    ("field", "value", "path"),
    [
        ("cap_drop", ["BOGUS"], "services.main.cap_drop"),
        ("cap_drop", "ALL", "services.main.cap_drop"),
        ("cap_add", ["ALL"], "services.main.cap_add"),
        ("security_opt", ["apparmor=unconfined"], "services.main.security_opt[0]"),
        ("security_opt", ["seccomp=/etc/profile.json"], "services.main.security_opt[0]"),
        ("security_opt", "no-new-privileges", "services.main.security_opt"),
        ("group_add", ["wheel"], "services.main.group_add[0]"),
        ("group_add", "999", "services.main.group_add"),
        ("ulimits", {"memlock": 1}, "services.main.ulimits.memlock"),
        ("ulimits", {"nofile": {"soft": 1, "hard": 2}}, "services.main.ulimits.nofile"),
        ("ulimits", {"nofile": 2_000_000}, "services.main.ulimits.nofile"),
        ("pids_limit", 70_000, "services.main.pids_limit"),
        ("pids_limit", "many", "services.main.pids_limit"),
    ],
)
def test_unrepresentable_values_are_rejected_at_their_path(field: str, value: object, path: str) -> None:
    assert _rejected(_service(**{field: value})) == [path]


def _opensandbox(caps: Capabilities) -> Capabilities:
    """OpenSandbox on the internal dialect: every security option, and its privileged-runtime limits."""
    return replace(caps, security=SECURITY_OPTIONS, combination_errors=combination_errors)


def _admission(caps: Capabilities, **fields: Any) -> list[str]:
    project = normalize(_service(**fields))
    assert not project.rejected, project.findings
    return list(admission_errors(plan_project(project), caps))


@pytest.mark.parametrize("extra", [{"privileged": True}, {"devices": ["/dev/net/tun"], "cap_add": ["NET_ADMIN"]}])
def test_opensandbox_does_not_narrow_its_privileged_runtime(caps: Capabilities, extra: dict[str, Any]) -> None:
    # The parser accepts the combination; the backend's declared limit refuses it at admission.
    osb = replace(_opensandbox(caps), privileged=True, devices=frozenset({"tun"}))
    assert any("narrow" in e for e in _admission(osb, **extra, cap_drop=["ALL"]))
    assert any("narrow" in e for e in _admission(osb, **extra, security_opt=["no-new-privileges"]))
    assert not _admission(osb, **extra, group_add=[999], ulimits={"nofile": 1024}, pids_limit=100)
    assert not _admission(replace(osb, combination_errors=no_combination_limits), **extra, cap_drop=["ALL"])


def test_opensandbox_privileged_runtime_accepts_only_the_tun_net_admin_pair(caps: Capabilities) -> None:
    osb = replace(_opensandbox(caps), privileged=True, devices=frozenset({"tun"}))
    assert any("NET_ADMIN" in e for e in _admission(osb, privileged=True, cap_add=["SYS_ADMIN"]))
    assert not _admission(osb, privileged=True, devices=["/dev/net/tun"], cap_add=["NET_ADMIN"])
    assert _options(privileged=True, devices=["/dev/net/tun"], cap_add=["NET_ADMIN"]).cap_add == {"NET_ADMIN"}


@pytest.mark.asyncio
async def test_opensandbox_does_not_request_the_net_admin_its_privileged_runtime_holds(
    clock: Any, caps: Capabilities
) -> None:
    spec = replace(_spec("db"), devices=frozenset({"tun"}), security=SecurityOptions(cap_add=frozenset({"NET_ADMIN"})))
    body = await _create_body(clock, caps, spec, filesystem=INTERNAL)
    assert SECURITY_EXTENSIONS["cap_add"] not in body["extensions"]


def test_wire_format_carries_only_what_is_declared() -> None:
    assert security_extensions(SecurityOptions()) == {}
    keys = SECURITY_EXTENSIONS
    assert security_extensions(
        SecurityOptions(
            cap_drop=frozenset({"ALL"}),
            cap_add=frozenset({"NET_RAW", "NET_ADMIN"}),
            no_new_privileges=True,
            seccomp_unconfined=True,
            group_add=(999, 4242),
            ulimits={"nproc": 8192, "nofile": 65535},
            pids_limit=4096,
        )
    ) == {
        keys["cap_drop"]: "ALL",
        keys["cap_add"]: "NET_ADMIN,NET_RAW",
        keys["no_new_privileges"]: "true",
        keys["seccomp"]: "unconfined",
        keys["group_add"]: "999,4242",
        keys["ulimits"]: "nofile=65535,nproc=8192",
        keys["pids_limit"]: "4096",
    }


@pytest.mark.asyncio
async def test_only_the_internal_dialect_sends_security_extensions(clock: Any, caps: Capabilities) -> None:
    spec = replace(_spec("db"), security=SecurityOptions(cap_drop=frozenset({"ALL"}), pids_limit=64))
    body = await _create_body(clock, caps, spec, filesystem=INTERNAL)
    assert body["extensions"] == {
        "project": "p1",
        SECURITY_EXTENSIONS["cap_drop"]: "ALL",
        SECURITY_EXTENSIONS["pids_limit"]: "64",
    }
    assert (await _create_body(clock, caps, spec))["extensions"] == {"project": "p1"}
    with pytest.raises(ValueError, match="cap-drop"):
        _platform(lambda r: httpx.Response(200), clock, caps=caps, extensions={SECURITY_EXTENSIONS["cap_drop"]: "ALL"})


@pytest.mark.parametrize(
    "bad",
    [
        {"cap_drop": frozenset({"BOGUS"})},
        {"cap_add": frozenset({"ALL"})},
        {"group_add": (0,)},
        {"ulimits": {"memlock": 1}},
        {"pids_limit": 0},
    ],
)
def test_options_validate_what_the_platform_would_refuse(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        SecurityOptions(**bad)


def test_admission_refuses_a_deployment_that_cannot_apply_them(caps: Capabilities) -> None:
    project = normalize(_service(cap_drop=["ALL"]))
    plan = plan_project(project)
    assert list(admission_errors(plan, replace(caps, security=SECURITY_OPTIONS))) == []
    assert list(admission_errors(plan, replace(caps, security=frozenset()))) == [
        "main: deployment cannot apply security options ['cap_drop']"
    ]
    assert not list(admission_errors(plan_project(normalize(_service())), caps))


def test_filesystem_dialect_switches_the_capability_off_for_upstream(caps: Capabilities) -> None:
    on = replace(caps, security=SECURITY_OPTIONS)
    assert FilesystemSettings("upstream").capabilities(on).security == frozenset()
    assert INTERNAL.capabilities(on).security == SECURITY_OPTIONS


def _running(echo: dict[str, str]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"id": "sec"})
        return httpx.Response(
            200,
            json={
                "id": "sec",
                "status": {"state": "Running"},
                "readOnlyRootFilesystem": False,
                "tmpfsMounts": [],
                "extensions": {"project": "p1", **echo},
            },
        )

    return handler


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("echo", "ok"),
    [
        ({SECURITY_EXTENSIONS["cap_drop"]: "ALL", SECURITY_EXTENSIONS["no_new_privileges"]: "true"}, True),
        ({SECURITY_EXTENSIONS["cap_drop"]: "ALL"}, False),  # a declared option the platform did not apply
        ({SECURITY_EXTENSIONS["cap_drop"]: "NET_RAW", SECURITY_EXTENSIONS["no_new_privileges"]: "true"}, False),
        ({}, False),
        ({SECURITY_EXTENSIONS["cap_drop"]: "ALL", SECURITY_EXTENSIONS["no_new_privileges"]: "maybe"}, False),
    ],
)
async def test_effective_options_must_match_what_was_declared(
    clock: Any, caps: Capabilities, echo: dict[str, str], ok: bool
) -> None:
    platform = _platform(_running(echo), clock, caps=replace(caps, security=SECURITY_OPTIONS), filesystem=INTERNAL)
    spec = replace(_spec("db"), security=SecurityOptions(cap_drop=frozenset({"ALL"}), no_new_privileges=True))
    handle = await clock.run(platform.create(spec))
    if ok:
        assert (await clock.run(platform.get(handle.iid))).status is InstanceStatus.RUNNING
    else:
        with pytest.raises(FlotillaError, match="container security") as failure:
            await clock.run(platform.get(handle.iid))
        assert failure.value.category is ErrorCategory.INVALID and not failure.value.retryable
    await platform.aclose()


@pytest.mark.asyncio
async def test_undeclared_options_are_not_verified(clock: Any, caps: Capabilities) -> None:
    platform = _platform(_running({}), clock, caps=caps, filesystem=INTERNAL)
    handle = await clock.run(platform.create(_spec("db")))
    assert (await clock.run(platform.get(handle.iid))).status is InstanceStatus.RUNNING
    await platform.aclose()


def test_upload_owner_checks_only_backend_required_capabilities(caps: Capabilities) -> None:
    caps = replace(caps, security=SECURITY_OPTIONS)
    plan = plan_project(normalize(_service(cap_drop=["ALL"])))
    unit = plan.units["main"]
    upload = (Upload(source=None, target="/data"),)

    def errors(uid: int, security: SecurityOptions) -> list[str]:
        context = replace(unit.context, uid=uid, gid=uid)
        changed = replace(unit, uploads=upload, context=context, security=security)
        return list(admission_errors(replace(plan, units={"main": changed}), caps))

    dropped = SecurityOptions(cap_drop=frozenset({"ALL"}))
    assert not errors(1000, dropped)
    caps = INTERNAL.capabilities(caps)
    assert caps.file_owner_needs == {"SETUID", "SETGID"}
    assert any("SETGID, SETUID" in e for e in errors(1000, dropped))
    assert errors(1000, SecurityOptions(cap_drop=frozenset({"SETGID"}))) == [
        "main: uploads owned by 1000:1000 require capabilities removed by cap_drop: SETGID"
    ]
    assert not errors(0, dropped)
    assert not errors(1000, replace(dropped, cap_add=frozenset({"SETUID", "SETGID"})))
    assert not errors(1000, SecurityOptions(cap_drop=frozenset({"NET_RAW"})))
