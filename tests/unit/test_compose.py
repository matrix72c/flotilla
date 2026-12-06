"""Compose interpolation and normalization."""

from __future__ import annotations

from typing import Any

import pytest

from flotilla.compose.model import Dependency, Healthcheck, NetworkAttachment, VolumeMount
from flotilla.compose.normalize import KEEPALIVE, normalize
from flotilla.compose.units import parse_duration
from flotilla.platform.base import TmpfsMount

# ───────────────────────────── Interpolation ─────────────────────────────


@pytest.mark.parametrize(
    ("value", "seconds"), [("5s", 5.0), ("1m30s", 90.0), ("500ms", 0.5), ("2h", 7200.0), (10, 10.0), ("1.5s", 1.5)]
)
def test_parse_duration(value: object, seconds: float) -> None:
    assert parse_duration(value, path="x") == seconds


@pytest.mark.parametrize("value", ["", "5", "5x", "s5", True, None, "1m-3s"])
def test_parse_duration_rejects(value: object) -> None:
    with pytest.raises(ValueError):
        parse_duration(value, path="x")


# ───────────────────────────── Harbor keep-alive override ─────────────────────────────


# ───────────────────────────── Normalization ─────────────────────────────


def _norm(services: dict[str, Any], **top: Any) -> Any:
    doc = {"services": {"main": {"image": "m", "command": list(KEEPALIVE)}, **services}, **top}
    return normalize(doc)


def _paths(project: Any, kind: str) -> set[str]:
    return {f.path for f in project.findings if f.kind == kind}


def test_short_forms_expand() -> None:
    p = _norm(
        {
            "db": {"image": "pg", "networks": ["back"]},
            "app": {
                "image": "app",
                "command": "run --fast",
                "depends_on": ["db"],
                "environment": ["A=1", "B=x=y"],
                "networks": {"back": {"aliases": ["api"]}},
            },
        },
        networks={"back": {}},
    )
    assert not p.rejected
    app = p.services["app"]
    assert app.command == ("run", "--fast")  # Compose shell words
    assert app.depends_on == {"db": Dependency()}
    assert app.environment == {"A": "1", "B": "x=y"}
    assert app.networks == {"back": NetworkAttachment(aliases=("api",))}
    assert p.services["main"].networks == {"default": NetworkAttachment()}  # no networks declared -> default
    assert set(p.networks) == {"back", "default"}


def test_network_mode_none_means_no_networks() -> None:
    p = _norm({"init": {"image": "i", "network_mode": "none"}})
    assert p.services["init"].networks == {}
    assert not p.rejected


@pytest.mark.parametrize(
    ("test", "argv"),
    [
        (["CMD", "curl", "-f", "http://x"], ("curl", "-f", "http://x")),
        (["CMD-SHELL", "pg_isready || exit 1"], ("/bin/sh", "-c", "pg_isready || exit 1")),
        ("pg_isready", ("/bin/sh", "-c", "pg_isready")),
    ],
)
def test_healthcheck_test_forms(test: object, argv: tuple[str, ...]) -> None:
    p = _norm(
        {"db": {"image": "pg", "healthcheck": {"test": test, "interval": "2s", "retries": 30, "start_period": "1m"}}}
    )
    assert p.services["db"].healthcheck == Healthcheck(test=argv, interval_s=2.0, retries=30, start_period_s=60.0)


@pytest.mark.parametrize("hc", [{"disable": True}, {"test": ["NONE"]}])
def test_healthcheck_disabled(hc: dict[str, Any]) -> None:
    p = _norm({"db": {"image": "pg", "healthcheck": hc}})
    assert p.services["db"].healthcheck is None and p.services["db"].healthcheck_disabled


def test_volumes_long_syntax() -> None:
    p = _norm(
        {
            "app": {
                "image": "a",
                "volumes": [
                    {"type": "volume", "source": "data", "target": "/data", "volume": {"nocopy": True}},
                    {"type": "bind", "source": "./conf", "target": "/etc/conf", "read_only": True, "bind": {}},
                ],
            }
        },
        volumes={"data": {}},
    )
    assert p.services["app"].volumes == (
        VolumeMount("volume", "data", "/data"),
        VolumeMount("bind", "./conf", "/etc/conf", read_only=True),
    )


@pytest.mark.parametrize(
    ("svc", "path"),
    [
        ({"image": "a", "volumes": ["./x:/x:unsupported"]}, "services.app.volumes[0]"),
        ({"image": "a", "volumes": [{"type": "bind", "source": "/etc", "target": "/x"}]}, "services.app.volumes[0]"),
        ({"image": "a", "volumes": [{"type": "bind", "source": "../up", "target": "/x"}]}, "services.app.volumes[0]"),
        ({"image": "a", "volumes": [{"type": "volume", "source": "ghost", "target": "/x"}]}, "services.app.volumes[0]"),
        ({"image": "a", "read_only": "true"}, "services.app.read_only"),
        ({"image": "a", "pid": "service:main"}, "services.app.pid"),
        ({"image": "a", "network_mode": "host"}, "services.app.network_mode"),
        ({"image": "a", "network_mode": "service:main"}, "services.app.network_mode"),
        ({"image": "a", "cap_drop": ["BOGUS"]}, "services.app.cap_drop"),
        ({"image": "a", "frobnicate": 1}, "services.app.frobnicate"),
        ({"image": "a", "networks": {"ghost": {}}}, "services.app.networks.ghost"),
        (
            {"image": "a", "networks": {"default": {"ipv4_address": "fd00::5"}}},
            "services.app.networks.default.ipv4_address",
        ),
        ({"image": "a", "environment": {"FROM_HOST": None}}, "services.app.environment.FROM_HOST"),
        ({"image": "a", "depends_on": {"ghost": {"condition": "service_started"}}}, "services.app.depends_on.ghost"),
        ({"image": "a", "healthcheck": {"interval": "bad"}}, "services.app.healthcheck"),
        ({"build": {"context": "."}}, "services.app.build"),
        ({"image": "a", "sysctls": {"kernel.panic": 1}}, "services.app.sysctls.kernel.panic"),
        ({"image": "a", "dns": ["resolver.local"]}, "services.app.dns"),
        ({}, "services.app"),  # no image
    ],
)
def test_rejections_report_field_path(svc: dict[str, Any], path: str) -> None:
    p = _norm({"app": svc})
    assert path in _paths(p, "reject"), p.findings


def test_read_only_is_preserved_for_every_service() -> None:
    proxy = {"image": "kali", "entrypoint": ["python3", "/opt/model-api-proxy/proxy.py"], "read_only": True}
    p = _norm({"model-api-proxy": proxy})
    assert not p.rejected and p.services["model-api-proxy"].readonly_rootfs
    p = _norm({"model-api-proxy": {**proxy, "entrypoint": ["sh", "-c", "write-things"]}})
    assert not p.rejected and p.services["model-api-proxy"].readonly_rootfs


@pytest.mark.parametrize(
    ("network", "path", "kind"),
    [
        ({"driver": "bridge", "internal": True, "ipam": {}}, None, None),
        ({"driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}}, "driver_opts", "note"),
        ({"driver_opts": {"com.docker.network.driver.mtu": "1400"}}, "driver_opts", "note"),
        ({"driver_opts": {"com.docker.network.bridge.enable_icc": "false"}}, "driver_opts", "reject"),
        ({"driver": "overlay"}, "driver", "reject"),
        ({"external": True}, "external", "reject"),
    ],
)
def test_network_definitions(network: dict[str, Any], path: str | None, kind: str | None) -> None:
    p = _norm({"app": {"image": "a", "networks": ["n"]}}, networks={"n": network})
    if path is None:
        assert not p.findings and p.networks["n"].internal == bool(network.get("internal"))
    else:
        assert any(f.path.startswith(f"networks.n.{path}") and f.kind == kind for f in p.findings), p.findings


def test_top_level_extension_fields_are_recorded_not_rejected() -> None:
    """Anchors are resolved by the config adapter, so a surviving `x-` key carries nothing to act on."""
    project = normalize(
        {
            "services": {"main": {"image": "a"}},
            "x-common": {"image": "a", "restart": "no"},
            "x-harbor-bridge": "v1",
        }
    )
    assert not project.rejected, project.findings
    assert sorted((f.path, f.kind) for f in project.findings) == [
        ("x-common", "note"),
        ("x-harbor-bridge", "note"),
    ]


def test_include_is_unimplemented() -> None:
    project = normalize({"services": {"main": {"image": "a"}}, "include": ["other.yaml"]})
    assert [(f.path, f.kind) for f in project.findings] == [("include", "unimplemented")]


def test_equivalent_fields_are_recorded() -> None:
    p = _norm(
        {
            "app": {
                "image": "a",
                "init": True,
                "restart": "always",
                "tmpfs": ["/tmp"],
                "ports": [{"target": 53, "protocol": "udp"}, {"target": 80, "protocol": "tcp"}],
                "networks": {"default": {"gw_priority": 1}},
                "depends_on": {"main": {"condition": "service_started", "restart": True}},
                "hostname": "kafka",
            }
        }
    )
    assert {
        "services.app.init",
        "services.app.restart",
        "services.app.ports",
        "services.app.depends_on.main.restart",
        "services.app.networks.default.gw_priority",
    } <= _paths(p, "note")
    assert "services.app.hostname" not in _paths(p, "note")
    assert not {f.path for f in p.findings if f.kind == "reject"} & {
        "services.app.init",
        "services.app.ports",
        "services.app.hostname",
    }
    app = p.services["app"]
    assert (app.restart, tuple(m.mount_path for m in app.tmpfs), app.udp_ports, app.hostname) == (
        "always",
        ("/tmp",),
        (53,),
        "kafka",
    )
    assert "services.app.tmpfs" not in _paths(p, "note")


def test_unsized_tmpfs_keeps_docker_semantics_until_planning() -> None:
    p = _norm({"app": {"image": "a", "tmpfs": ["/tmp", "/cache:size=8m"]}})
    assert not p.rejected
    assert p.services["app"].tmpfs == (TmpfsMount("/tmp"), TmpfsMount("/cache", 8 * 1024**2))


def test_missing_main_is_rejected() -> None:
    p = normalize({"services": {"db": {"image": "pg"}}})
    assert "services" in _paths(p, "reject")


def test_unknown_top_level_key_rejected() -> None:
    p = normalize({"services": {"main": {"image": "m"}}, "unknown": {}})
    assert "unknown" in _paths(p, "reject")


def test_privileged_is_a_warning_on_the_privileged_runtime() -> None:
    project = normalize({"services": {"main": {"image": "r.io/app", "privileged": True}}})
    assert not project.rejected
    assert [(f.path, f.kind) for f in project.findings] == [("services.main.privileged", "note")]
    assert project.services["main"].privileged
    off = normalize({"services": {"main": {"image": "r.io/app", "privileged": False}}})
    assert not off.findings and not off.services["main"].privileged
    bad = normalize({"services": {"main": {"image": "r.io/app", "privileged": "yes"}}})
    assert [f.path for f in bad.findings if f.kind == "reject"] == ["services.main.privileged"]


# ───────────────────────────── extra_hosts, links, volumes_from ─────────────────────────────


def test_extra_hosts_accepts_literal_addresses_in_both_syntaxes() -> None:
    mapping = _norm({"app": {"image": "a", "extra_hosts": {"license": "10.9.9.9", "v6": "2001:db8::1"}}})
    listed = _norm({"app": {"image": "a", "extra_hosts": ["license:10.9.9.9", "v6:2001:db8::1"]}})
    for p in (mapping, listed):
        assert not p.rejected, p.findings
        assert p.services["app"].extra_hosts == {"license": "10.9.9.9", "v6": "2001:db8::1"}
        assert "services.app.extra_hosts" in _paths(p, "note")


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ({"gw": "host-gateway"}, "services.app.extra_hosts.gw"),
        ({"api": "api.internal"}, "services.app.extra_hosts.api"),
        ({"api": 10}, "services.app.extra_hosts.api"),
        (["noseparator"], "services.app.extra_hosts[0]"),
        ("api:1.2.3.4", "services.app.extra_hosts"),
    ],
)
def test_extra_hosts_rejects_what_has_no_address(value: object, path: str) -> None:
    p = _norm({"app": {"image": "a", "extra_hosts": value}})
    assert path in _paths(p, "reject"), p.findings


def test_links_publish_an_alias_on_a_shared_network() -> None:
    p = _norm(
        {
            "app": {"image": "a", "networks": ["back"], "links": ["db:database"]},
            "db": {"image": "d", "networks": ["back"]},
        },
        networks={"back": {}},
    )
    assert not p.rejected, p.findings
    assert p.services["db"].networks["back"].aliases == ("database",)
    assert p.services["app"].networks["back"].aliases == ()


def test_links_without_a_shared_network_join_the_default_one() -> None:
    p = _norm(
        {
            "app": {"image": "a", "networks": ["front"], "links": ["db"]},
            "db": {"image": "d", "networks": ["back"]},
        },
        networks={"front": {}, "back": {}},
    )
    assert not p.rejected, p.findings
    assert set(p.services["app"].networks) == {"front", "default"}
    assert set(p.services["db"].networks) == {"back", "default"}
    assert p.services["db"].networks["default"].aliases == ("db",)


@pytest.mark.parametrize("links", [["ghost"], ["app"], [{"service": "db"}], "db"])
def test_links_reject_what_cannot_be_named(links: object) -> None:
    p = _norm({"app": {"image": "a", "links": links}, "db": {"image": "d"}})
    assert p.rejected, p.findings


def test_volumes_from_copies_the_donor_mounts_folding_read_only() -> None:
    p = _norm(
        {
            "app": {"image": "a", "volumes_from": ["db:ro"]},
            "db": {"image": "d", "volumes": ["data:/var/lib/data", "./conf:/etc/conf:ro"]},
        },
        volumes={"data": {}},
    )
    assert not p.rejected, p.findings
    assert p.services["app"].volumes == (
        VolumeMount("volume", "data", "/var/lib/data", read_only=True),
        VolumeMount("bind", "./conf", "/etc/conf", read_only=True),
    )
    assert "services.app.volumes_from" in _paths(p, "note")


def test_volumes_from_keeps_the_donor_flags_without_ro() -> None:
    p = _norm(
        {"app": {"image": "a", "volumes_from": ["db"]}, "db": {"image": "d", "volumes": ["data:/data"]}},
        volumes={"data": {}},
    )
    assert p.services["app"].volumes == (VolumeMount("volume", "data", "/data"),)


def test_volumes_from_rejects_a_target_this_service_already_mounts() -> None:
    """The layout keys mounts by target: a silent replacement would hand one service the other's data."""
    p = _norm(
        {
            "app": {"image": "a", "volumes": ["own:/data"], "volumes_from": ["db"]},
            "db": {"image": "d", "volumes": ["data:/data"]},
        },
        volumes={"data": {}, "own": {}},
    )
    assert "services.app.volumes_from.db" in _paths(p, "reject"), p.findings


@pytest.mark.parametrize("value", [["ghost"], ["app"], ["container:other"], ["db:rx"], "db"])
def test_volumes_from_rejects_sources_outside_the_project(value: object) -> None:
    p = _norm({"app": {"image": "a", "volumes_from": value}, "db": {"image": "d"}})
    assert p.rejected, p.findings


# ───────────────────────────── secrets and configs ─────────────────────────────


def test_file_attachments_become_read_only_binds_with_compose_default_paths() -> None:
    p = _norm(
        {
            "app": {
                "image": "a",
                "secrets": ["db_password", {"source": "cert", "target": "server.pem"}],
                "configs": [{"source": "nginx", "target": "/etc/nginx/nginx.conf"}],
            }
        },
        secrets={"db_password": {"file": "./pass.txt"}, "cert": {"file": "keys/cert.pem"}},
        configs={"nginx": {"file": "nginx.conf"}},
    )
    assert not p.rejected, p.findings
    assert p.services["app"].volumes == (
        VolumeMount("bind", "pass.txt", "/run/secrets/db_password", read_only=True),
        VolumeMount("bind", "keys/cert.pem", "/run/secrets/server.pem", read_only=True),
        VolumeMount("bind", "nginx.conf", "/etc/nginx/nginx.conf", read_only=True),
    )


def test_top_level_attachments_reject_every_nonfile_form() -> None:
    p = _norm(
        {},
        secrets={
            "env": {"environment": "TOKEN"},
            "ext": {"external": True},
            "lost": {},
            "driver": {"file": "a", "name": "b"},
        },
        configs={"inline": {"content": "x"}},
    )
    rejected = _paths(p, "reject")
    assert rejected == {
        "secrets.env.environment",
        "secrets.env",
        "secrets.ext.external",
        "secrets.lost",
        "secrets.driver.name",
        "configs.inline.content",
        "configs.inline",
    }, p.findings


@pytest.mark.parametrize("file", ["/etc/passwd", "../outside.txt"])
def test_attachment_sources_must_stay_inside_the_task(file: str) -> None:
    p = _norm({"app": {"image": "a", "secrets": ["s"]}}, secrets={"s": {"file": file}})
    assert "secrets.s.file" in _paths(p, "reject")


@pytest.mark.parametrize(
    "entry",
    [
        {"source": "ghost"},
        {"source": "s", "uid": "0"},
        {"source": "s", "gid": "0"},
        {"source": "s", "mode": 0o444},
        {"source": "s", "target": "../escape"},
        {"source": "s", "unknown": 1},
        {"source": 7},
        ["s", "s"],
    ],
)
def test_service_attachments_reject_what_cannot_be_honored(entry: object) -> None:
    p = _norm({"app": {"image": "a", "secrets": entry}}, secrets={"s": {"file": "s.txt"}})
    assert p.rejected, p.findings


def test_service_attachment_targets_must_not_duplicate_a_mount() -> None:
    p = _norm(
        {"app": {"image": "a", "volumes": ["./s.txt:/run/secrets/s"], "secrets": ["s"]}},
        secrets={"s": {"file": "s.txt"}},
    )
    assert "services.app.secrets[0]" in _paths(p, "reject")
    assert p.rejected


def test_an_undeclared_top_level_attachment_is_dropped_silently() -> None:
    """Like an unused network or volume: nothing references it, so nothing reserves it."""
    p = _norm({"app": {"image": "a"}}, secrets={"unused": {"file": "x.txt"}})
    assert not p.rejected and not p.findings, p.findings


@pytest.mark.parametrize(
    ("fields", "path"),
    [
        ({"scale": 2}, "scale"),
        ({"profiles": ["dev"]}, "profiles"),
        ({"extends": "base"}, "extends"),
        ({"healthcheck": {"interval": "5s"}}, "healthcheck"),
        ({"volumes": ["/data"]}, "volumes[0]"),
        ({"volumes": [{"type": "volume", "target": "/data"}]}, "volumes[0]"),
    ],
)
def test_unimplemented_features_block_planning(fields: dict[str, Any], path: str) -> None:
    project = _norm({"app": {"image": "a", **fields}})
    assert project.rejected
    assert _paths(project, "unimplemented") == {f"services.app.{path}"}
    assert not _paths(project, "reject")


def test_equivalents_and_inactive_requests() -> None:
    project = _norm(
        {
            "app": {
                "image": "a",
                "platform": "linux/amd64",
                "domainname": "example",
                "memswap_limit": 0,
                "tty": False,
                "stdin_open": False,
            }
        }
    )
    assert not project.rejected
    assert project.services["app"].memswap_limit is None
    assert _paths(project, "note") == {"services.app.platform", "services.app.domainname"}
