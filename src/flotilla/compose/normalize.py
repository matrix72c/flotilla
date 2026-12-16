"""Normalize supported Compose semantics and report unsupported fields."""

from __future__ import annotations

import ipaddress
import posixpath
import re
import shlex
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, Literal, cast

from flotilla.compose.model import (
    MAIN,
    Condition,
    Dependency,
    Finding,
    Healthcheck,
    NetworkAttachment,
    NetworkDef,
    Project,
    Service,
    VolumeDriver,
    VolumeMount,
)
from flotilla.compose.paths import valid_name
from flotilla.compose.units import parse_duration
from flotilla.models.filesystem import TmpfsMount, memory_bytes, validate_mounts
from flotilla.models.platform import (
    CAPABILITIES,
    TASK_DEVICE_PATHS,
    ULIMIT_RANGES,
    SecurityOptions,
    TaskDevice,
    cpu,
    memory,
)

DEFAULT_NETWORK = "default"
KEEPALIVE = ("sh", "-c", "sleep infinity")

# Service fields that are only recorded: they do not affect flotilla's behavior.
_EQUIVALENT = {
    "domainname": "recorded only; the sandbox domain name is not set",
    "platform": "the pinned image digest fixes its platform; the planner does not select another image",
    "labels": "metadata only; not applied as Docker container labels",
    "expose": "does not publish ports or restrict peer connectivity in Compose",
    "init": "recorded only; the sandbox supplies its own PID 1",
    "logging": "recorded only; output is collected through the exec API",
    "pull_policy": "recorded only; planning pins each image to a digest",
}
# Why a rejected field is not supported, which is also what to do about it. The documented table
# carries the same category for every key, and a test keeps the two from drifting. A field whose
# semantics a backend could honor is not here: it is carried into the plan and admission checks it
# against the deployment's capabilities.
#
#   unimplemented  flotilla's own work, not done yet
#   out-of-scope   a different job than orchestration; preparation consumes published images
#   isolation      honoring it would break the isolation each sandbox has from the others and the host
#   cross-run      it shares state across runs, which every run must keep to itself
Category = Literal["unimplemented", "out-of-scope", "isolation", "cross-run"]

_REJECT: dict[str, tuple[Category, str]] = {
    "build": (
        "out-of-scope",
        "building an image is a different job from orchestrating one; "
        "preparation consumes images that are already published",
    ),
    "cgroup": ("isolation", "cgroup placement outside its own would share the host's or another sandbox's"),
    "pid": ("isolation", "sharing a pid namespace joins this service to another or to the host"),
    "ipc": ("isolation", "sharing an ipc namespace joins this service to another or to the host"),
    "userns_mode": ("isolation", "leaving the user namespace the deployment chose would share the host's"),
    "runtime": ("isolation", "the container runtime is the deployment's isolation boundary, not the task's choice"),
    "extends": ("unimplemented", "merging a service from another definition is not implemented"),
    "profiles": ("unimplemented", "selecting Compose profiles is not implemented"),
    "scale": ("unimplemented", "replicas would be several sandboxes; not implemented yet"),
}
# Bridge driver options with no effect on platform networks.
_BRIDGE_OPTIONS = frozenset(
    {
        "com.docker.network.bridge.name",
        "com.docker.network.driver.mtu",
        "com.docker.network.bridge.gateway_mode_ipv4",
        "com.docker.network.bridge.gateway_mode_ipv6",
    }
)
_HANDLED = {
    "image", "command", "entrypoint", "environment", "working_dir", "user", "healthcheck", "depends_on",
    "networks", "network_mode", "volumes", "tmpfs", "shm_size", "restart", "privileged", "hostname", "ports",
    "cpus", "mem_limit", "deploy", "container_name", "devices", "cap_add", "extra_hosts",
    "cap_drop", "security_opt", "group_add", "ulimits", "pids_limit",
    "memswap_limit", "sysctls", "dns", "dns_search", "dns_opt",
    "links", "volumes_from", "read_only", "secrets", "configs", "stop_signal", "stop_grace_period",
}  # fmt: skip


class _Collector:
    """Findings so far: what the dialect rejected outright, and what it recorded as non-effecting notes."""

    def __init__(self) -> None:
        self.findings: list[Finding] = []

    def note(self, path: str, reason: str) -> None:
        self.findings.append(Finding(path, "note", reason))

    def unimplemented(self, path: str, reason: str) -> None:
        self.findings.append(Finding(path, "unimplemented", reason))

    def reject(self, path: str, reason: str) -> None:
        self.findings.append(Finding(path, "reject", reason))


def normalize(compose: Mapping[str, Any], *, require_main: bool = True) -> Project:
    """Translate resolved Compose config output to the runtime model.

    The input is already merged and interpolated by the official Compose config
    adapter, so nothing here substitutes variables or opens further files.

    A Harbor task has the agent service `main`; a task that declares its own Actors
    names none, and reads its Compose input with `require_main` off.
    """
    c = _Collector()
    for key in compose:
        if key.startswith("x-"):
            # The config adapter resolves anchors before this point, so a surviving
            # extension field is leftover metadata. Compose strips the service-,
            # network- and volume-level ones, which is why only the top level needs this.
            c.note(key, "extension field; recorded only, nothing here reads it")
        elif key == "include":
            if isinstance(compose[key], list):
                c.unimplemented(key, "including additional Compose files is not implemented")
            else:
                c.reject(key, "must be a list of Compose files")
        elif key not in ("services", "networks", "volumes", "secrets", "configs", "name", "version"):
            c.reject(key, "unsupported top-level field")
    raw_services = compose.get("services")
    if not isinstance(raw_services, dict) or not raw_services:
        raise ValueError("services: expected a nonempty mapping")

    network_defs = _networks({} if compose.get("networks") is None else compose["networks"], c)
    volumes = _top_volumes({} if compose.get("volumes") is None else compose["volumes"], c)
    attachments = {
        field: _top_files(compose.get(field), field, c)
        for field in ("secrets", "configs")
        if compose.get(field) is not None
    }

    services: dict[str, Service] = {}
    links: dict[str, tuple[tuple[str, str], ...]] = {}
    donors: dict[str, tuple[tuple[str, bool], ...]] = {}
    for name, raw in raw_services.items():
        raw = {} if raw is None else raw
        path = f"services.{name}"
        if not valid_name(name) or not isinstance(raw, dict):
            c.reject(path, "service name must be a safe identifier and its definition a mapping")
            continue
        env_raw = _environment(raw.get("environment"), f"{path}.environment", c)
        rest = {k: v for k, v in raw.items() if k != "environment"}
        services[name] = _service(name, rest, env_raw, set(volumes), attachments, c)
        links[name] = _links(raw.get("links"), f"{path}.links", c)
        donors[name] = _volumes_from(raw.get("volumes_from"), f"{path}.volumes_from", c)

    if require_main and MAIN not in services and not any(f.path.startswith(f"services.{MAIN}") for f in c.findings):
        c.reject("services", f"missing agent service {MAIN}")
    _apply_links(services, links, c)
    _apply_volumes_from(services, donors, c)
    _check_references(services, network_defs, c)
    used = {n for s in services.values() for n in s.networks}
    if DEFAULT_NETWORK in used and DEFAULT_NETWORK not in network_defs:
        network_defs[DEFAULT_NETWORK] = NetworkDef()
    # A declared network or volume nothing mounts is dropped, as Compose drops it: it would
    # otherwise reserve attempt-owned storage no service can reach.
    mounted = {m.source for s in services.values() for m in s.volumes if m.kind == "volume"}
    return Project(
        services=services,
        networks={k: v for k, v in network_defs.items() if k in used},
        volumes=frozenset(set(volumes) & mounted),
        volume_drivers={k: v for k, v in volumes.items() if k in mounted and v is not None},
        findings=tuple(c.findings),
    )


def _service(
    name: str,
    raw: dict[str, Any],
    env: dict[str, str],
    volumes: set[str],
    attachments: Mapping[str, Mapping[str, str]],
    c: _Collector,
) -> Service:
    path = f"services.{name}"
    for key in raw:
        if key in _HANDLED:
            continue
        if key in ("tty", "stdin_open"):
            if _boolean(raw[key], f"{path}.{key}", c):
                c.note(f"{path}.{key}", "ignored: no terminal is attached in a sandbox")
        elif key in _EQUIVALENT:
            if key in ("domainname", "platform") and not isinstance(raw[key], str):
                c.reject(f"{path}.{key}", "must be a string")
            else:
                c.note(f"{path}.{key}", _EQUIVALENT[key])
        elif key in _REJECT:
            category, reason = _REJECT[key]
            if key == "scale" and (type(raw[key]) is not int or raw[key] < 0):
                c.reject(f"{path}.{key}", "must be a nonnegative integer")
            elif key == "profiles" and not (
                isinstance(raw[key], list) and all(isinstance(item, str) and item for item in raw[key])
            ):
                c.reject(f"{path}.{key}", "must be a list of profile names")
            elif key == "extends" and not (
                isinstance(raw[key], str) or (isinstance(raw[key], dict) and isinstance(raw[key].get("service"), str))
            ):
                c.reject(f"{path}.{key}", "must name a service")
            elif category == "unimplemented":
                c.unimplemented(f"{path}.{key}", reason)
            else:
                c.reject(f"{path}.{key}", reason)
        else:
            c.reject(f"{path}.{key}", "unsupported field")

    if raw.get("privileged") is True:
        c.note(
            f"{path}.privileged",
            "runs on the privileged runtime: root holds all capabilities in its own user namespace, not on the host",
        )
    devices = _devices(raw.get("devices"), f"{path}.devices", c)
    cap_add: frozenset[str] = frozenset()
    if raw.get("cap_add") not in (None, []):
        cap_add = _capabilities(raw["cap_add"], f"{path}.cap_add", c, allow_all=False) or frozenset()
    security = _security(raw, path, cap_add, c)
    if "image" not in raw and "extends" not in raw:
        c.reject(path, "no image")
    hc, hc_disabled = _healthcheck(raw.get("healthcheck"), f"{path}.healthcheck", c)
    mounts = list(_volumes(raw.get("volumes"), f"{path}.volumes", volumes, c))
    occupied = {m.target for m in mounts}
    for field in ("secrets", "configs"):
        mounts.extend(_attachments(raw.get(field), f"{path}.{field}", field, attachments.get(field, {}), occupied, c))
    tmpfs = (*_tmpfs(raw.get("tmpfs"), f"{path}.tmpfs", c), *_long_tmpfs(raw.get("volumes"), f"{path}.volumes", c))
    try:
        validate_mounts(tmpfs, (m.target for m in mounts))
    except ValueError as exc:
        c.reject(f"{path}.tmpfs", str(exc))
    return Service(
        name=name,
        resources=_resources(raw, path, c),
        image=_opt_str(raw.get("image"), f"{path}.image", c),
        command=_argv(raw.get("command"), f"{path}.command", c),
        entrypoint=_argv(raw.get("entrypoint"), f"{path}.entrypoint", c),
        environment=env,
        working_dir=_opt_str(raw.get("working_dir"), f"{path}.working_dir", c),
        user=_opt_str(raw.get("user"), f"{path}.user", c),
        healthcheck=hc,
        healthcheck_disabled=hc_disabled,
        depends_on=_depends_on(raw.get("depends_on"), f"{path}.depends_on", c),
        networks=_service_networks(raw, path, c),
        volumes=tuple(mounts),
        tmpfs=tmpfs,
        shm_size_bytes=_shm_size(raw.get("shm_size"), f"{path}.shm_size", c),
        readonly_rootfs=_boolean(raw.get("read_only", False), f"{path}.read_only", c),
        restart=_restart(raw.get("restart"), f"{path}.restart", c),
        stop_signal=_stop_signal(raw.get("stop_signal", "SIGTERM"), f"{path}.stop_signal", c),
        stop_grace_s=parse_duration(raw.get("stop_grace_period", "10s"), path=f"{path}.stop_grace_period"),
        privileged=_boolean(raw.get("privileged", False), f"{path}.privileged", c),
        devices=devices,
        security=security,
        extra_hosts=_extra_hosts(raw.get("extra_hosts"), f"{path}.extra_hosts", c),
        container_name=_hostname(raw.get("container_name"), f"{path}.container_name", c, field="container_name"),
        hostname=_hostname(raw.get("hostname"), f"{path}.hostname", c, field="hostname"),
        memswap_limit=_memswap_limit(raw.get("memswap_limit"), f"{path}.memswap_limit", c),
        dns=_strings(raw.get("dns"), f"{path}.dns", c, addresses=True),
        dns_search=_strings(raw.get("dns_search"), f"{path}.dns_search", c),
        dns_opt=_strings(raw.get("dns_opt"), f"{path}.dns_opt", c),
        sysctls=_sysctls(raw.get("sysctls"), f"{path}.sysctls", c),
        udp_ports=_ports(raw.get("ports"), f"{path}.ports", c),
    )


def _stop_signal(value: object, path: str, c: _Collector) -> str:
    """A signal name (`SIGTERM`, `TERM`) or number, as Docker takes it; kept as the `SIG...` name or the number."""
    text = str(value).strip().upper() if isinstance(value, str | int) and not isinstance(value, bool) else ""
    if text.isdecimal() and 0 < int(text) < 65:
        return text
    name = text if text.startswith("SIG") else f"SIG{text}"
    if not re.fullmatch(r"SIG(RT(MIN|MAX)([+-]\d+)?|[A-Z0-9]+)", name) or name == "SIG":
        c.reject(path, f"not a signal: {value!r}")
        return "SIGTERM"
    return name


def _devices(value: object, path: str, c: _Collector) -> frozenset[TaskDevice]:
    """Host device nodes: only `/dev/fuse`, `/dev/kvm` and `/dev/net/tun`, at the same path, with `rwm` access.

    Accepts short syntax (`src[:dst[:perms]]`) and the long form the official Compose config emits.
    """
    if value is None:
        return frozenset()
    if not isinstance(value, list):
        c.reject(path, "must be a list")
        return frozenset()
    out: set[TaskDevice] = set()
    for i, item in enumerate(value):
        p = f"{path}[{i}]"
        source: object
        target: object
        permissions: object
        if isinstance(item, str):
            parts = item.split(":")
            if len(parts) > 3:
                c.reject(p, "must be source[:target[:permissions]]")
                continue
            source = parts[0]
            target = parts[1] if len(parts) > 1 else source
            permissions = parts[2] if len(parts) > 2 else None
        elif isinstance(item, dict):
            extra = sorted(set(item) - {"source", "target", "permissions"})
            if extra:
                c.reject(f"{p}.{extra[0]}", "unsupported device field")
                continue
            source, target, permissions = item.get("source"), item.get("target"), item.get("permissions")
        else:
            c.reject(p, "must be a string or mapping")
            continue
        device = TASK_DEVICE_PATHS.get(source) if isinstance(source, str) else None
        if device is None:
            c.reject(p, f"only {', '.join(sorted(TASK_DEVICE_PATHS))} are supported")
        elif target != source:
            c.reject(p, "device must keep its host path inside the sandbox")
        elif permissions not in (None, "rwm"):
            c.reject(p, "device permissions other than rwm are not supported")
        else:
            out.add(device)
    return frozenset(out)


def _capabilities(value: object, path: str, c: _Collector, *, allow_all: bool) -> frozenset[str] | None:
    if not isinstance(value, list) or not all(isinstance(cap, str) for cap in value):
        c.reject(path, "must be a list of capability names")
        return None
    names = frozenset(cap.upper().removeprefix("CAP_") for cap in value)
    if "ALL" in names and not allow_all:
        c.reject(path, "ALL is accepted only in cap_drop")
        return None
    if unknown := sorted(names - CAPABILITIES - {"ALL"}):
        c.reject(path, f"unknown capabilities {unknown}")
        return None
    return names


def _security(raw: Mapping[str, Any], path: str, cap_add: frozenset[str], c: _Collector) -> SecurityOptions:
    cap_drop: frozenset[str] = frozenset()
    if raw.get("cap_drop") not in (None, []):
        cap_drop = _capabilities(raw["cap_drop"], f"{path}.cap_drop", c, allow_all=True) or frozenset()
    no_new_privileges, seccomp_unconfined = _security_opt(raw.get("security_opt"), f"{path}.security_opt", c)
    options = SecurityOptions(
        cap_drop=cap_drop,
        cap_add=cap_add,
        no_new_privileges=no_new_privileges,
        seccomp_unconfined=seccomp_unconfined,
        group_add=_group_add(raw.get("group_add"), f"{path}.group_add", c),
        ulimits=_ulimits(raw.get("ulimits"), f"{path}.ulimits", c),
        pids_limit=_pids_limit(raw.get("pids_limit"), f"{path}.pids_limit", c),
    )
    return options


def _security_opt(value: object, path: str, c: _Collector) -> tuple[bool, bool]:
    """`no-new-privileges[:true|false]` and `seccomp=unconfined`, in the `:` or `=` spelling. Everything else
    (`apparmor=`, `label=`, seccomp profile paths) is rejected, since each is a different mechanism."""
    if value is None:
        return False, False
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        c.reject(path, "must be a list of strings")
        return False, False
    no_new_privileges = seccomp_unconfined = False
    for i, item in enumerate(value):
        key, _, setting = item.replace("=", ":", 1).partition(":")
        if key == "no-new-privileges" and setting in ("", "true", "false"):
            no_new_privileges = no_new_privileges or setting != "false"
        elif key == "seccomp" and setting == "unconfined":
            seccomp_unconfined = True
            c.note(
                f"{path}[{i}]", "seccomp filtering is off inside the sandbox; the sandbox is still the isolation domain"
            )
        else:
            c.reject(f"{path}[{i}]", "only no-new-privileges and seccomp=unconfined are supported")
    return no_new_privileges, seccomp_unconfined


def _group_add(value: object, path: str, c: _Collector) -> tuple[int, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        c.reject(path, "must be a list")
        return ()
    gids: list[int] = []
    for i, item in enumerate(value):
        text = str(item) if isinstance(item, int) and not isinstance(item, bool) else item
        if not isinstance(text, str) or not text.isascii() or not text.isdigit():
            c.reject(f"{path}[{i}]", "only numeric gids are supported: a group name resolves inside the image")
        elif int(text) not in gids:
            gids.append(int(text))
    return tuple(gids)


def _ulimits(value: object, path: str, c: _Collector) -> dict[str, int]:
    """`nofile` and `nproc`, one value or `soft` equal to `hard`: the platform applies a single value to both."""
    out: dict[str, int] = {}
    for name, raw in _mapping(value, path, c).items():
        p = f"{path}.{name}"
        if name not in ULIMIT_RANGES:
            c.reject(p, f"only {', '.join(sorted(ULIMIT_RANGES))} are supported")
            continue
        if isinstance(raw, dict) and set(raw) == {"soft", "hard"} and raw["soft"] == raw["hard"]:
            raw = raw["soft"]
        low, high = ULIMIT_RANGES[name]
        if isinstance(raw, bool) or not isinstance(raw, int):
            c.reject(p, "must be one integer, or soft and hard with the same value")
        elif not low <= raw <= high:
            c.reject(p, f"must be between {low} and {high}")
        else:
            out[name] = raw
    return out


def _pids_limit(value: object, path: str, c: _Collector) -> int | None:
    """`0` and `-1` mean unlimited in Docker, which is also what an undeclared sandbox gets."""
    if value is None or (isinstance(value, int) and not isinstance(value, bool) and value in (0, -1)):
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65_536:
        c.reject(path, "must be an integer between 1 and 65536")
        return None
    return value


def _boolean(value: object, path: str, c: _Collector) -> bool:
    if isinstance(value, bool):
        return value
    c.reject(path, "must be a boolean true or false")
    return False


def _mapping(value: object, path: str, c: _Collector) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    c.reject(path, "must be a mapping")
    return {}


def _opt_str(value: object, path: str, c: _Collector) -> str | None:
    if value is None:
        return None
    if isinstance(value, str | int) and not isinstance(value, bool):
        return str(value)
    c.reject(path, f"expected a string: {value!r}")
    return None


def _argv(value: object, path: str, c: _Collector) -> tuple[str, ...] | None:
    """Compose shell words; write sh -c explicitly when a shell is needed."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            return tuple(shlex.split(value))
        except ValueError as exc:
            c.reject(path, f"unbalanced quotes in command: {exc}")
            return None
    if isinstance(value, list) and all(isinstance(x, str | int | float) for x in value):
        return tuple(str(x) for x in value)
    c.reject(path, f"unrecognized syntax: {value!r}")
    return None


def _environment(value: object, path: str, c: _Collector) -> dict[str, str]:
    """Mapping or `K=V` list; key-only (null) entries take the host env in Compose; there is none here, so reject."""
    if value is None:
        return {}
    items: list[tuple[str, object]]
    if isinstance(value, dict):
        items = list(value.items())
    elif isinstance(value, list):
        items = []
        for x in value:
            key, sep, text = str(x).partition("=")
            items.append((key, text if sep else None))
    else:
        c.reject(path, f"unrecognized syntax: {value!r}")
        return {}
    out: dict[str, str] = {}
    for k, v in items:
        if v is None:
            c.reject(f"{path}.{k}", "key-only variable inherits the host env; the build host env never enters tasks")
            continue
        if not isinstance(v, str | int | float | bool):
            c.reject(f"{path}.{k}", "environment values must be scalars")
            continue
        out[str(k)] = _scalar(v)
    return out


def _scalar(v: object) -> str:
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _healthcheck(value: object, path: str, c: _Collector) -> tuple[Healthcheck | None, bool]:
    if value is None:
        return None, False
    if not isinstance(value, dict):
        c.reject(path, f"unrecognized syntax: {value!r}")
        return None, False
    if _boolean(value.get("disable", False), f"{path}.disable", c):
        return None, True
    for key in value:
        if key not in ("test", "interval", "timeout", "retries", "start_period", "start_interval", "disable"):
            c.reject(f"{path}.{key}", "unsupported healthcheck field")
    test = value.get("test")
    argv: tuple[str, ...]
    if isinstance(test, str):
        argv = ("/bin/sh", "-c", test)
    elif isinstance(test, list) and test and test[0] == "NONE":
        return None, True
    elif isinstance(test, list) and len(test) >= 2 and test[0] == "CMD":
        argv = tuple(str(x) for x in test[1:])
    elif isinstance(test, list) and len(test) == 2 and test[0] == "CMD-SHELL":
        argv = ("/bin/sh", "-c", str(test[1]))
    elif test is None:
        argv = ()  # Validate timings before attributing an inherited test to missing framework support.
    else:
        c.reject(f"{path}.test", f"unrecognized syntax: {test!r}")
        return None, False
    try:
        retries = value.get("retries", 3)
        if isinstance(retries, bool) or not isinstance(retries, int):
            raise ValueError("healthcheck.retries must be an integer")
        hc = Healthcheck(
            test=argv,
            interval_s=parse_duration(value.get("interval", "30s"), path=f"{path}.interval"),
            timeout_s=parse_duration(value.get("timeout", "30s"), path=f"{path}.timeout"),
            retries=retries,
            start_period_s=parse_duration(value.get("start_period", "0s"), path=f"{path}.start_period"),
            start_interval_s=parse_duration(value.get("start_interval", "5s"), path=f"{path}.start_interval"),
        )
    except ValueError as exc:
        c.reject(path, str(exc))
        return None, False
    if hc.interval_s <= 0 or hc.timeout_s <= 0 or hc.retries < 1:
        c.reject(path, "healthcheck interval and timeout must be > 0 and retries >= 1")
        return None, False
    if not argv:
        c.unimplemented(path, "overriding timings while inheriting the image HEALTHCHECK test is not implemented")
        return None, False
    return hc, False


_CONDITIONS: tuple[Condition, ...] = ("service_started", "service_healthy", "service_completed_successfully")


def _depends_on(value: object, path: str, c: _Collector) -> dict[str, Dependency]:
    if value is None:
        return {}
    if isinstance(value, list):
        return {str(n): Dependency() for n in value}
    if not isinstance(value, dict):
        c.reject(path, f"unrecognized syntax: {value!r}")
        return {}
    out: dict[str, Dependency] = {}
    for dep, spec in value.items():
        spec = _mapping(spec, f"{path}.{dep}", c)
        cond = spec.get("condition", "service_started")
        if cond not in _CONDITIONS:
            c.reject(f"{path}.{dep}.condition", f"unknown condition: {cond!r}")
            continue
        for key in spec:
            if key == "restart":
                if spec[key]:
                    c.note(f"{path}.{dep}.restart", "services are never restarted during a run")
            elif key not in ("condition", "required"):
                c.reject(f"{path}.{dep}.{key}", "unsupported depends_on field")
        out[str(dep)] = Dependency(
            condition=cast(Condition, cond), required=_boolean(spec.get("required", True), f"{path}.{dep}.required", c)
        )
    return out


def _service_networks(raw: Mapping[str, Any], path: str, c: _Collector) -> dict[str, NetworkAttachment]:
    mode = raw.get("network_mode")
    nets = raw.get("networks")
    if mode is not None:
        if nets:
            c.reject(path, "network_mode and networks cannot both be set")
        if mode == "none":
            return {}
        reason = (
            "sharing a network namespace needs two containers in one sandbox; a sandbox runs exactly one"
            if str(mode).startswith(("service:", "container:"))
            else "not meaningful in an isolated sandbox"
        )
        c.reject(f"{path}.network_mode", reason)
        return {}
    if nets is None:
        return {DEFAULT_NETWORK: NetworkAttachment()}
    if isinstance(nets, list):
        return {str(n): NetworkAttachment() for n in nets}
    if not isinstance(nets, dict):
        c.reject(f"{path}.networks", f"unrecognized syntax: {nets!r}")
        return {}
    out: dict[str, NetworkAttachment] = {}
    for net, spec in nets.items():
        spec = _mapping(spec, f"{path}.networks.{net}", c)
        addresses: list[str] = []
        for key in spec:
            if key in ("gw_priority", "priority"):
                if spec[key] != 0:
                    c.note(f"{path}.networks.{net}.{key}", "egress follows the sandbox policy, not a gateway choice")
            elif key in ("ipv4_address", "ipv6_address"):
                version = 4 if key == "ipv4_address" else 6
                try:
                    address = ipaddress.ip_address(str(spec[key]))
                except ValueError:
                    address = None
                if address is None or address.version != version:
                    c.reject(f"{path}.networks.{net}.{key}", f"must be an IPv{version} address")
                else:
                    addresses.append(str(address))
            elif key != "aliases":
                c.reject(f"{path}.networks.{net}.{key}", "unsupported network field")
        aliases = [] if spec.get("aliases") is None else spec["aliases"]
        if not isinstance(aliases, list) or any(not valid_name(alias) for alias in aliases):
            c.reject(f"{path}.networks.{net}.aliases", "aliases must be a list of valid hostnames")
            aliases = []
        out[str(net)] = NetworkAttachment(aliases=tuple(aliases), addresses=tuple(addresses))
    return out


def _volumes(value: object, path: str, named: set[str], c: _Collector) -> tuple[VolumeMount, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        c.reject(path, f"unrecognized syntax: {value!r}")
        return ()
    out: list[VolumeMount] = []
    for i, v in enumerate(value):
        p = f"{path}[{i}]"
        if isinstance(v, str):
            parts = v.split(":")
            if len(parts) == 1 and v.startswith("/"):
                v = {"type": "volume", "target": v}
            elif len(parts) in (2, 3) and (len(parts) == 2 or parts[2] in ("ro", "rw")):
                short_source, short_target = parts[:2]
                v = {
                    "type": "bind" if short_source.startswith((".", "/", "~")) else "volume",
                    "source": short_source,
                    "target": short_target,
                    "read_only": len(parts) == 3 and parts[2] == "ro",
                }
        if not isinstance(v, dict):
            c.reject(
                p,
                "volumes must use long syntax, an absolute target, or source:target[:ro|rw]",
            )
            continue
        kind = v.get("type")
        target = v.get("target")
        if not isinstance(target, str) or not target.startswith("/"):
            c.reject(p, f"target must be an absolute path: {target!r}")
            continue
        target = posixpath.normpath(target)
        if target == "/":
            c.reject(p, "mounting at the root directory is not supported")
            continue
        if kind == "tmpfs":
            continue
        if kind not in ("volume", "bind"):
            c.reject(p, f"unsupported volume type: {kind!r}")
            continue
        source = v.get("source")
        if kind == "volume" and "source" not in v:
            c.unimplemented(p, "anonymous volumes are not implemented")
            continue
        if not isinstance(source, str) or not source:
            c.reject(p, "source must be a nonempty string")
            continue
        for key in v:
            if key not in ("type", "source", "target", "read_only", "volume", "bind"):
                c.reject(f"{p}.{key}", "unsupported volume field")
        volume_opts = _mapping(v.get("volume"), f"{p}.volume", c)
        for key in volume_opts:
            if key != "nocopy":
                c.reject(f"{p}.volume.{key}", "unsupported volume option")
        if _boolean(volume_opts.get("nocopy", False), f"{p}.volume.nocopy", c):
            # `nocopy` only opts out of Docker's copy-up, which flotilla does not do:
            # a named volume always starts empty, so the option is already the behavior.
            c.note(f"{p}.volume.nocopy", "a named volume always starts empty, so nothing is copied out of the image")
        bind_opts = _mapping(v.get("bind"), f"{p}.bind", c)
        for key in bind_opts:
            if key not in ("create_host_path",):
                c.reject(f"{p}.bind.{key}", "unsupported bind field")
        if kind == "volume" and source not in named:
            c.reject(p, f"references undeclared named volume: {source}")
            continue
        if kind == "bind" and (source.startswith("/") or ".." in source.split("/")):
            c.reject(p, f"bind source is outside the task directory: {source}")
            continue
        _boolean(bind_opts.get("create_host_path", True), f"{p}.bind.create_host_path", c)
        out.append(
            VolumeMount(
                kind=kind,
                source=source,
                target=target,
                read_only=_boolean(v.get("read_only", False), f"{p}.read_only", c),
            )
        )
    return tuple(out)


def _top_files(value: object, field: str, c: _Collector) -> dict[str, str]:
    """Top-level `secrets`/`configs` in the file form: name -> path relative to the environment directory.

    An engine-held entry shares state across trials, and the environment and content forms are
    not implemented; both are rejected, so only a file that travels with the task remains.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        c.reject(field, f"unrecognized syntax: {value!r}")
        return {}
    out: dict[str, str] = {}
    for name, spec in value.items():
        path = f"{field}.{name}"
        if not valid_name(name):
            c.reject(path, "names must start with a letter or digit and contain only letters, digits, _, ., and -")
            continue
        spec = _mapping(spec, path, c)
        for key in spec:
            if key == "external":
                c.reject(f"{path}.external", f"external {field} shared across trials do not exist in training")
            elif key in ("environment", "content"):
                c.reject(f"{path}.{key}", "only the file form is implemented")
            elif key != "file":
                c.reject(f"{path}.{key}", f"unsupported {field.removesuffix('s')} field")
        source = spec.get("file")
        if "file" not in spec:
            if "external" not in spec:
                c.reject(path, "must declare file or external")
            continue
        if not isinstance(source, str) or not source:
            c.reject(f"{path}.file", "must be a path inside the task directory")
            continue
        if source.startswith("/") or ".." in source.split("/"):
            c.reject(f"{path}.file", f"source is outside the task directory: {source}")
            continue
        out[str(name)] = posixpath.normpath(source)
    return out


def _attachments(
    value: object,
    path: str,
    field: str,
    files: Mapping[str, str],
    occupied: set[str],
    c: _Collector,
) -> tuple[VolumeMount, ...]:
    """Service-level `secrets`/`configs`: each becomes a read-only bind of one task file.

    Compose mounts these per container from task-local files, which here is a per-sandbox upload:
    the file lands owned by the service's own identity and keeps the mode of its source file, so
    `uid`, `gid` and `mode` are not applied and are rejected rather than silently ignored.
    """
    if value is None:
        return ()
    if not isinstance(value, list):
        c.reject(path, f"unrecognized syntax: {value!r}")
        return ()
    kind = field.removesuffix("s")
    default_dir = "/run/secrets" if field == "secrets" else ""
    out: list[VolumeMount] = []
    for i, item in enumerate(value):
        p = f"{path}[{i}]"
        source: object
        target: object
        if isinstance(item, str):
            source, target = item, None
        elif isinstance(item, dict):
            extra = sorted(set(item) - {"source", "target", "uid", "gid", "mode"})
            if extra:
                c.reject(f"{p}.{extra[0]}", f"unsupported {kind} field")
            if "uid" in item or "gid" in item:
                c.reject(p, "the file lands owned by the identity that runs the service; uid and gid are not applied")
            if "mode" in item:
                c.reject(p, "the file keeps the mode of its source file; set that mode on the file in the task")
            source, target = item.get("source"), item.get("target")
        else:
            c.reject(p, f"must be the {kind} name or a mapping with source and target")
            continue
        if not isinstance(source, str) or not valid_name(source):
            c.reject(f"{p}.source", f"must name a declared top-level {kind}")
            continue
        if source not in files:
            c.reject(p, f"references undeclared {kind}: {source}")
            continue
        name = source if target is None else target
        if not isinstance(name, str) or not name or ".." in name.split("/"):
            c.reject(f"{p}.target", f"target must be a file name or an absolute path: {target!r}")
            continue
        full = posixpath.normpath(name if name.startswith("/") else f"{default_dir}/{name}")
        if full == "/":
            c.reject(f"{p}.target", "target cannot be the root directory")
            continue
        if full in occupied:
            c.reject(p, f"duplicate mount target: {full}")
            continue
        occupied.add(full)
        out.append(VolumeMount(kind="bind", source=files[source], target=full, read_only=True))
    return tuple(out)


def _tmpfs(value: object, path: str, c: _Collector) -> tuple[TmpfsMount, ...]:
    if value is None:
        return ()
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list):
        c.reject(path, f"unrecognized syntax: {value!r}")
        return ()
    out: list[TmpfsMount] = []
    for i, item in enumerate(items):
        p = f"{path}[{i}]"
        if not isinstance(item, str):
            c.reject(p, "tmpfs must be an absolute directory with optional rw, size, mode, uid, gid options")
            continue
        target, separator, text = item.partition(":")
        options: dict[str, object] = {}
        if separator:
            for option in text.split(","):
                if option == "rw":
                    continue
                key, equals, val = option.partition("=")
                if not equals or key not in ("size", "mode", "uid", "gid") or key in options:
                    c.reject(p, f"unsupported or duplicate tmpfs option: {key}")
                else:
                    options[key] = val
        mount = _tmpfs_mount(target, options, p, c)
        if mount is not None:
            out.append(mount)
    return tuple(out)


def _long_tmpfs(value: object, path: str, c: _Collector) -> tuple[TmpfsMount, ...]:
    if not isinstance(value, list):
        return ()
    out: list[TmpfsMount] = []
    for i, v in enumerate(value):
        if not isinstance(v, dict) or v.get("type") != "tmpfs":
            continue
        p = f"{path}[{i}]"
        for key in v:
            if key not in ("type", "target", "tmpfs", "read_only"):
                c.reject(f"{p}.{key}", "unsupported tmpfs mount field")
        if _boolean(v.get("read_only", False), f"{p}.read_only", c):
            c.reject(f"{p}.read_only", "read-only tmpfs is not supported by the lifecycle API")
        opts = _mapping(v.get("tmpfs"), f"{p}.tmpfs", c)
        for key in opts:
            if key not in ("size", "mode"):
                c.reject(f"{p}.tmpfs.{key}", "unsupported long-syntax tmpfs option; use short syntax for uid/gid")
        mount = _tmpfs_mount(v.get("target"), opts, p, c)
        if mount is not None:
            out.append(mount)
    return tuple(out)


def _tmpfs_mount(target: object, options: Mapping[str, object], path: str, c: _Collector) -> TmpfsMount | None:
    try:
        if not isinstance(target, str):
            raise ValueError("tmpfs target must be a canonical absolute directory")
        size = memory_bytes(memory(options["size"])) if "size" in options else None
        mode = options.get("mode", "1777")
        if isinstance(mode, str) and re.fullmatch(r"[0-7]{1,4}", mode):
            mode = int(mode, 8)
        if type(mode) is not int:
            raise ValueError("tmpfs mode must be an octal string or YAML octal integer")
        ids = []
        for name in ("uid", "gid"):
            value = options.get(name, 0)
            if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
                value = int(value)
            if type(value) is not int:
                raise ValueError(f"tmpfs {name} must be a nonnegative integer")
            ids.append(value)
        return TmpfsMount(target, size, mode, ids[0], ids[1])
    except ValueError as exc:
        c.reject(path, str(exc))
        return None


def _memswap_limit(value: object, path: str, c: _Collector) -> int | None:
    if value is None or (type(value) in (str, int) and value in (0, "0")):
        return None  # Docker treats zero as unset
    if type(value) in (str, int) and value in (-1, "-1"):
        return -1
    try:
        return memory_bytes(memory(value))
    except ValueError as exc:
        c.reject(path, str(exc))
        return None


def _shm_size(value: object, path: str, c: _Collector) -> int | None:
    if value is None:
        return None
    try:
        if isinstance(value, bool):
            raise ValueError("shm_size must be a byte count or K/M/G/T quantity")
        return memory_bytes(memory(value))
    except ValueError as exc:
        c.reject(path, str(exc))
        return None


_ON_FAILURE_COUNT = re.compile(r"on-failure:[1-9][0-9]*")


def _restart(value: object, path: str, c: _Collector) -> str:
    if value is None or value is False:
        return "no"
    text = str(value)
    if text in ("no", "always", "unless-stopped", "on-failure") or _ON_FAILURE_COUNT.fullmatch(text):
        if text != "no":
            c.note(
                path,
                "restarted by a backend that declares restart; elsewhere an exit Docker restarts voids the run",
            )
        return text
    c.reject(path, f"unknown restart policy: {text!r}")
    return "no"


def _extra_hosts(value: object, path: str, c: _Collector) -> dict[str, str]:
    """Static `/etc/hosts` entries, accepted only for literal addresses.

    flotilla already writes each sandbox's hosts file to publish peer service names, so a literal
    mapping simply joins that block. `host-gateway` is rejected at the value level: a sandbox has
    no host to reach, so there is nothing for the name to resolve to. A mapped address is still
    subject to the deployment's egress policy, which decides whether it is reachable at all.
    """
    if value is None:
        return {}
    items: list[tuple[object, object]]
    if isinstance(value, dict):
        items = list(value.items())
    elif isinstance(value, list):
        items = []
        for i, item in enumerate(value):
            if not isinstance(item, str) or ":" not in item:
                c.reject(f"{path}[{i}]", "must be `name:address`")
                continue
            head, _, tail = item.partition(":")
            items.append((head, tail))
    else:
        c.reject(path, "must be a mapping or a list of `name:address`")
        return {}
    out: dict[str, str] = {}
    for name, address in items:
        p = f"{path}.{name}" if isinstance(name, str) else path
        if not valid_name(name):
            c.reject(p, "host name must be a valid hostname")
            continue
        if not isinstance(address, str):
            c.reject(p, "address must be a string")
            continue
        if address == "host-gateway":
            c.reject(p, "`host-gateway` has no counterpart: a sandbox has no host to reach")
            continue
        try:
            ipaddress.ip_address(address)
        except ValueError:
            c.reject(p, f"address must be a literal IPv4 or IPv6 address, not {address!r}")
            continue
        out[str(name)] = address
    if out:
        c.note(path, "written into the sandbox's hosts file; reachability still follows the egress policy")
    return out


def _hostname(value: object, path: str, c: _Collector, *, field: str) -> str | None:
    if value is None:
        return None
    if not valid_name(value):
        c.reject(path, "must be a valid hostname")
        return None
    if field == "container_name":
        c.note(path, "added as a name peers resolve")
    return str(value)


def _ports(value: object, path: str, c: _Collector) -> tuple[int, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        c.reject(path, f"unrecognized syntax: {value!r}")
        return ()
    if value:
        c.note(path, "nothing is published; peers on a shared network reach every port")
    udp: list[int] = []
    for index, port in enumerate(value):
        field = f"{path}[{index}]"
        try:
            if isinstance(port, dict):
                protocol = port.get("protocol", "tcp")
                target = port.get("target")
                field += ".target"
            elif isinstance(port, (str, int)) and not isinstance(port, bool):
                raw, _, protocol = str(port).partition("/")
                protocol = protocol or "tcp"
                target = raw.rsplit(":", 1)[-1]
            else:
                raise ValueError("expected a port number, string or mapping")
            if protocol not in ("tcp", "udp"):
                raise ValueError("only tcp and udp are supported")
            if isinstance(target, bool) or not str(target).isdecimal():
                raise ValueError("target must be one numeric port; ranges are unsupported")
            number = int(str(target))
            if not 1 <= number <= 65535:
                raise ValueError("port must be between 1 and 65535")
            if protocol == "udp":
                udp.append(number)
        except ValueError as exc:
            c.reject(field, str(exc))
    return tuple(udp)


def _networks(value: object, c: _Collector) -> dict[str, NetworkDef]:
    if not isinstance(value, dict):
        c.reject("networks", f"unrecognized syntax: {value!r}")
        return {}
    out: dict[str, NetworkDef] = {}
    for name, spec in value.items():
        path = f"networks.{name}"
        spec = _mapping(spec, path, c)
        ipam: dict[str, Any] | None = None
        for key, v in spec.items():
            if key == "internal":
                continue
            if key == "driver":
                if v != "bridge":
                    c.reject(f"{path}.driver", f"only bridge is accepted: {v!r}")
            elif key == "ipam":
                if not isinstance(v, dict | None):
                    c.reject(f"{path}.ipam", "must be a mapping")
                elif v not in ({}, None) and v != {"driver": "default"}:
                    ipam = dict(v)
            elif key == "driver_opts":
                for opt in _mapping(v, f"{path}.driver_opts", c):
                    if opt in _BRIDGE_OPTIONS:
                        c.note(f"{path}.driver_opts.{opt}", "no effect on platform networks")
                    else:
                        c.reject(f"{path}.driver_opts.{opt}", "Docker bridge driver options are not implemented")
            elif key == "external":
                c.reject(f"{path}.external", "external networks shared across trials do not exist in training")
            else:
                c.reject(f"{path}.{key}", "unsupported network field")
        out[str(name)] = NetworkDef(internal=_boolean(spec.get("internal", False), f"{path}.internal", c), ipam=ipam)
    return out


def _top_volumes(value: object, c: _Collector) -> dict[str, VolumeDriver | None]:
    """Declared named volumes, with the driver each asks for (None is the default local driver, no options)."""
    if not isinstance(value, dict):
        c.reject("volumes", f"unrecognized syntax: {value!r}")
        return {}
    out: dict[str, VolumeDriver | None] = {}
    for name, spec in value.items():
        if not valid_name(name):
            c.reject(
                f"volumes.{name}",
                "volume names must start with a letter or digit and contain only letters, digits, _, ., and -",
            )
        fields = _mapping(spec, f"volumes.{name}", c)
        for key in fields:
            if key == "external":
                c.reject(f"volumes.{name}.external", "external volumes shared across trials do not exist in training")
            elif key not in ("driver", "driver_opts"):
                c.reject(f"volumes.{name}.{key}", "unsupported volume field")
        driver = fields.get("driver")
        if driver is not None and not isinstance(driver, str):
            c.reject(f"volumes.{name}.driver", "must be a string")
            driver = None
        options = {
            str(k): str(v) for k, v in _mapping(fields.get("driver_opts"), f"volumes.{name}.driver_opts", c).items()
        }
        default = driver in (None, "local") and not options
        out[str(name)] = None if default else VolumeDriver(driver=driver or "local", options=options)
    return out


def _links(value: object, path: str, c: _Collector) -> tuple[tuple[str, str], ...]:
    """`service` or `service:alias`: the alias another service resolves the target by."""
    if value is None:
        return ()
    if not isinstance(value, list):
        c.reject(path, "must be a list of `service[:alias]`")
        return ()
    out: list[tuple[str, str]] = []
    for i, item in enumerate(value):
        p = f"{path}[{i}]"
        if not isinstance(item, str):
            c.reject(p, "must be a string")
            continue
        target, _, alias = item.partition(":")
        alias = alias or target
        if not valid_name(target) or not valid_name(alias):
            c.reject(p, "must be `service[:alias]` with valid names")
            continue
        out.append((target, alias))
    return tuple(out)


def _apply_links(services: dict[str, Service], links: Mapping[str, tuple[tuple[str, str], ...]], c: _Collector) -> None:
    """Turn each link into an alias of the target on a network both services are on.

    Compose gives linked services a shared network, so when they have none in common both are
    attached to `default` rather than relaxing the plan's rule that a named service is a member
    of the network naming it. The alias is published on that network, so every member resolves
    it, not only the service that declared the link.
    """
    for name, declared in links.items():
        for target, alias in declared:
            path = f"services.{name}.links"
            if target not in services:
                c.reject(path, f"links to a nonexistent service: {target}")
                continue
            if target == name:
                c.reject(path, "a service cannot link to itself")
                continue
            shared = sorted(set(services[name].networks) & set(services[target].networks))
            net = shared[0] if shared else DEFAULT_NETWORK
            if not shared:
                c.note(path, f"linked services share a network: both joined {DEFAULT_NETWORK}")
                for end in (name, target):
                    attachments = dict(services[end].networks)
                    attachments.setdefault(net, NetworkAttachment())
                    services[end] = replace(services[end], networks=attachments)
            attachments = dict(services[target].networks)
            attachment = attachments[net]
            if alias not in attachment.aliases:
                attachments[net] = replace(attachment, aliases=(*attachment.aliases, alias))
                services[target] = replace(services[target], networks=attachments)
            c.note(
                f"{path}.{target}",
                f"{alias} resolves to {target} on network {net}, for every service on it, not only {name}",
            )


def _volumes_from(value: object, path: str, c: _Collector) -> tuple[tuple[str, bool], ...]:
    """`service` or `service:ro`: whose mounts to reuse, and whether to force them read-only."""
    if value is None:
        return ()
    if not isinstance(value, list):
        c.reject(path, "must be a list of `service[:ro|rw]`")
        return ()
    out: list[tuple[str, bool]] = []
    for i, item in enumerate(value):
        p = f"{path}[{i}]"
        if not isinstance(item, str):
            c.reject(p, "must be a string")
            continue
        if item.startswith("container:"):
            c.reject(p, "`container:` names a Docker container outside the project; there is none here")
            continue
        donor, _, mode = item.partition(":")
        if not valid_name(donor) or mode not in ("", "ro", "rw"):
            c.reject(p, "must be `service[:ro|rw]`")
            continue
        out.append((donor, mode == "ro"))
    return tuple(out)


def _apply_volumes_from(
    services: dict[str, Service], donors: Mapping[str, tuple[tuple[str, bool], ...]], c: _Collector
) -> None:
    """Copy a donor's declared mounts onto the user, as Docker copies a container's mounts.

    Only the donor's own `volumes` are copied: this does not follow the donor's own
    `volumes_from`. A target the user already mounts is a conflict and rejected, because the
    layout keys mounts by target and would otherwise silently drop one of them.
    """
    for name, declared in donors.items():
        for donor, read_only in declared:
            path = f"services.{name}.volumes_from"
            if donor not in services:
                c.reject(path, f"takes volumes from a nonexistent service: {donor}")
                continue
            if donor == name:
                c.reject(path, "a service cannot take volumes from itself")
                continue
            targets = {m.target for m in services[name].volumes}
            added: list[VolumeMount] = []
            for mount in services[donor].volumes:
                if mount.target in targets:
                    c.reject(f"{path}.{donor}", f"{mount.target} is already mounted by {name}")
                    continue
                added.append(replace(mount, read_only=mount.read_only or read_only))
            if added:
                services[name] = replace(services[name], volumes=(*services[name].volumes, *added))
                c.note(path, f"mounts {', '.join(m.target for m in added)} from {donor}")


def _check_references(services: Mapping[str, Service], networks: Mapping[str, NetworkDef], c: _Collector) -> None:
    for s in services.values():
        for net in s.networks:
            if net != DEFAULT_NETWORK and net not in networks:
                c.reject(f"services.{s.name}.networks.{net}", "references an undeclared network")
        for dep, d in s.depends_on.items():
            if dep not in services and d.required:
                c.reject(f"services.{s.name}.depends_on.{dep}", "depends on a nonexistent service")


def _resources(raw: Mapping[str, Any], path: str, c: _Collector) -> dict[str, str]:
    deploy = _mapping(raw.get("deploy"), f"{path}.deploy", c)
    for key in deploy:
        if key != "resources":
            c.reject(f"{path}.deploy.{key}", "unsupported deploy field")
    resources = _mapping(deploy.get("resources"), f"{path}.deploy.resources", c)
    for key in resources:
        if key != "limits":
            c.reject(f"{path}.deploy.resources.{key}", "only limits are supported; platform requests equal limits")
    limits = _mapping(resources.get("limits"), f"{path}.deploy.resources.limits", c)
    for key in limits:
        if key not in ("cpus", "memory"):
            c.reject(f"{path}.deploy.resources.limits.{key}", "unsupported resource limit")
    out = {}
    for field, alias, dest, parse in (
        ("cpus", "cpus", "cpu", cpu),
        ("mem_limit", "memory", "memory", memory),
    ):
        try:
            direct = parse(raw[field]) if field in raw else None
            nested = parse(limits[alias]) if alias in limits else None
            if direct is not None and nested is not None and direct != nested:
                raise ValueError("service and deploy.resources.limits declare conflicting resources")
            if (value := direct or nested) is not None:
                out[dest] = value
        except ValueError as exc:
            c.reject(f"{path}.{field}", str(exc))
    return out


def _strings(value: object, path: str, c: _Collector, *, addresses: bool = False) -> tuple[str, ...]:
    """One string or a list of them, as Compose takes `dns`, `dns_search` and `dns_opt`."""
    if value is None:
        return ()
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not all(isinstance(item, str) and item for item in items):
        c.reject(path, "must be a string or a list of strings")
        return ()
    if addresses:
        for item in items:
            try:
                ipaddress.ip_address(item)
            except ValueError:
                c.reject(path, f"not an IP address: {item!r}")
                return ()
    return tuple(items)


#: Kernel parameters that live in the sandbox's own namespaces (Docker's list): anything else is the host's.
_NAMESPACED_SYSCTLS = frozenset(
    {"kernel.msgmax", "kernel.msgmnb", "kernel.msgmni", "kernel.sem", "kernel.shmall", "kernel.shmmax",
     "kernel.shmmni", "kernel.shm_rmid_forced"}
)  # fmt: skip


def _sysctls(value: object, path: str, c: _Collector) -> dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, list):
        pairs: dict[str, object] = {}
        for item in value:
            key, sep, setting = str(item).partition("=")
            if not sep:
                c.reject(path, f"expected key=value: {item!r}")
                return {}
            pairs[key] = setting
        value = pairs
    out: dict[str, str] = {}
    for key, setting in _mapping(value, path, c).items():
        name = str(key)
        if name.startswith(("net.", "fs.mqueue.")) or name in _NAMESPACED_SYSCTLS:
            out[name] = str(setting)
        else:
            c.reject(f"{path}.{name}", "not namespaced: it would set the host's kernel for every sandbox on it")
    return out
