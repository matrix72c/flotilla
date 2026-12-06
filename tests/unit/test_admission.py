"""Admission: what a deployment's capabilities must honor for a plan to open (section 13)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from flotilla.compose.normalize import KEEPALIVE, normalize
from flotilla.compose.plan_task import PlanError
from flotilla.core.admission import admission_errors
from flotilla.platform.base import Capabilities
from flotilla.testing.planning import plan_project


def _project(services: dict[str, Any], **top: Any) -> Any:
    return normalize({"services": {"main": {"image": "m", "command": list(KEEPALIVE)}, **services}, **top})


def _errors(project: Any, caps: Capabilities) -> list[str]:
    return list(admission_errors(plan_project(project), caps))


def test_accepts_plain_multi_service(caps: Capabilities) -> None:
    assert not _errors(_project({"db": {"image": "pg"}}), caps)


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
    assert not _errors(_project(svc), replace(caps, privileged_runtime=True))
    readonly = _project({"k": {"image": "k", "privileged": True, "read_only": True}})
    with pytest.raises(PlanError, match="readonly_rootfs"):
        plan_project(readonly)  # readonly rootfs on the privileged runtime is refused at planning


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
        ("tty", True, True),
        ("stdin_open", True, True),
        ("memswap_limit", "128m", 128 * 1024**2),
        ("memswap_limit", -1, -1),
        ("restart", "on-failure:3", "on-failure:3"),
    ],
)
def test_independent_process_and_swap_requests(field: str, value: object, planned: object, caps: Capabilities) -> None:
    project = _project({"app": {"image": "a", "command": ["serve"], field: value}})
    plan = plan_project(project)
    assert getattr(plan.units["app"], field) == planned
    assert any(field in error for error in admission_errors(plan, caps))
    enabled: dict[str, Any] = {field: True}
    assert not list(admission_errors(plan, replace(caps, **enabled)))
