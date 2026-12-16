"""Admission: what a deployment's capabilities must honor for a plan to open (section 13)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from flotilla.compose.normalize import KEEPALIVE, normalize
from flotilla.core.admission import admission_errors
from flotilla.platform.base import Capabilities
from flotilla.platform.opensandbox.privileged import combination_errors
from flotilla.testing.planning import plan_project


def _project(services: dict[str, Any], **top: Any) -> Any:
    return normalize({"services": {"main": {"image": "m", "command": list(KEEPALIVE)}, **services}, **top})


def _errors(project: Any, caps: Capabilities) -> list[str]:
    return list(admission_errors(plan_project(project), caps))


def test_accepts_plain_multi_service(caps: Capabilities) -> None:
    assert not _errors(_project({"db": {"image": "pg"}}), caps)


@pytest.mark.parametrize("field", ["tty", "stdin_open"])
def test_terminal_settings_are_noted_but_do_not_block_planning(field: str, caps: Capabilities) -> None:
    project = _project({"app": {"image": "a", field: True}})
    [note] = project.findings
    assert (note.path, note.kind, note.reason) == (
        f"services.app.{field}",
        "note",
        "ignored: no terminal is attached in a sandbox",
    )
    assert not _errors(project, caps)


def test_multi_service_needs_link(caps: Capabilities) -> None:
    errors = _errors(_project({"db": {"image": "pg"}}), replace(caps, link=False))
    assert errors == ["deployment cannot connect this task's services"]
    # Single-service tasks are unaffected; network_mode: none services are not network members.
    assert not _errors(_project({"init": {"image": "i", "network_mode": "none"}}), replace(caps, link=False))


def test_network_none_units_and_internal_networks_need_nothing_extra(caps: Capabilities) -> None:
    project = _project({"init": {"image": "i", "network_mode": "none"}})
    assert not _errors(project, caps)
    internal = _project({"db": {"image": "pg"}}, networks={"default": {"internal": True}})
    assert not _errors(internal, caps)
    assert plan_project(internal).external_units == frozenset()


def test_too_many_members(caps: Capabilities) -> None:
    services = {f"s{i}": {"image": "x"} for i in range(10)}
    assert _errors(_project(services), caps)  # 10 + main = 11 > 10


def test_udp_needs_link_udp(caps: Capabilities) -> None:
    svc = {"dns": {"image": "d", "ports": [{"target": 53, "protocol": "udp"}]}}
    assert _errors(_project(svc), caps)
    assert not _errors(_project(svc), replace(caps, link_udp=True))


def test_privileged_needs_runtime(caps: Capabilities) -> None:
    svc = {"k": {"image": "k", "privileged": True}}
    assert _errors(_project(svc), caps)
    assert not _errors(_project(svc), replace(caps, privileged=True))
    # A combination limit is the backend's: planning accepts it, the declared limit refuses it at admission.
    readonly = _project({"k": {"image": "k", "privileged": True, "read_only": True}})
    supported = replace(caps, privileged=True, readonly_rootfs=True, native_tmpfs=True)
    assert not _errors(readonly, supported)
    assert any(
        "readonly_rootfs" in e for e in _errors(readonly, replace(supported, combination_errors=combination_errors))
    )


def test_volumes_need_shared_storage(caps: Capabilities) -> None:
    mount = {"type": "volume", "source": "data", "target": "/db"}
    # Two services sharing the volume keep it trial-owned storage; one alone would get an uploaded
    # empty directory and need nothing.
    project = _project(
        {"a": {"image": "a", "volumes": [mount]}, "b": {"image": "b", "volumes": [mount]}}, volumes={"data": {}}
    )
    assert not _errors(project, caps)
    assert _errors(project, replace(caps, shared_volume=False))


@pytest.mark.parametrize(
    ("field", "value", "planned"),
    [
        ("hostname", "worker", "worker"),
        ("memswap_limit", "128m", 128 * 1024**2),
        ("memswap_limit", -1, -1),
        ("dns", ["10.0.0.2"], ("10.0.0.2",)),
        ("dns_search", "corp.example", ("corp.example",)),
        ("sysctls", {"net.core.somaxconn": 1024}, {"net.core.somaxconn": "1024"}),
    ],
)
def test_independent_process_and_swap_requests(field: str, value: object, planned: object, caps: Capabilities) -> None:
    project = _project({"app": {"image": "a", "command": ["serve"], field: value}})
    plan = plan_project(project)
    assert getattr(plan.units["app"], field) == planned
    capability = "dns" if field.startswith("dns") else field
    assert any(capability in error for error in admission_errors(plan, caps))
    enabled: dict[str, Any] = {capability: True}
    assert not list(admission_errors(plan, replace(caps, **enabled)))


def test_addresses_ipam_and_volume_drivers_are_platform_dependent(caps: Capabilities) -> None:
    mount = {"type": "volume", "source": "data", "target": "/db"}
    project = _project(
        {
            "a": {"image": "a", "networks": {"n": {"ipv4_address": "10.5.0.5"}}, "volumes": [mount]},
            "b": {"image": "b", "networks": ["n"], "volumes": [mount]},
        },
        networks={"n": {"ipam": {"config": [{"subnet": "10.5.0.0/16"}]}}},
        volumes={"data": {"driver": "local", "driver_opts": {"type": "tmpfs", "device": "tmpfs"}}},
    )
    assert not project.rejected, project.findings
    plan = plan_project(project)
    assert plan.networks["n"].addresses == {"a": ("10.5.0.5",)}
    assert plan.networks["n"].ipam == {"config": [{"subnet": "10.5.0.0/16"}]}
    assert {v.key: v.driver_opts for v in plan.volumes if v.driver} == {"data": {"type": "tmpfs", "device": "tmpfs"}}
    errors = list(admission_errors(plan, caps))
    assert [e for e in errors if "fixed address" in e or "ipam" in e or "driver" in e] == errors and len(errors) == 3
    assert not list(admission_errors(plan, replace(caps, static_ip=True, ipam=True, volume_driver=True)))
