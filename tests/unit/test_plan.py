"""Pure-function layer of a trial: plan validation, depends_on layering, topology and egress, hosts, volumes."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from flotilla.core import network, volumes
from flotilla.models.paths import relative_path
from flotilla.models.plan import (
    Dependency,
    ExecContext,
    Healthcheck,
    Network,
    TrialPlan,
    TrialVolume,
    Unit,
    Upload,
)
from flotilla.platform.base import ExternalPolicy, Resources, SharedVolume, TmpfsMount
from flotilla.platform.opensandbox import hosts

CTX = ExecContext(env={"PATH": "/usr/bin:/bin"}, uid=0, gid=0, cwd="/")
RES = Resources(cpu="1", memory="1Gi")
CALLER = ExternalPolicy(mode="allowlist", hosts=("gateway.internal",))
TASK_DIR = Path("/task")


def _unit(**kw: object) -> Unit:
    base = Unit(image="x@sha256:1", resources=RES, context=CTX, command=("run",))
    return replace(base, **kw)  # type: ignore[arg-type]


def _web_app_db() -> TrialPlan:
    """main + web + app + db all on the default network; app depends on db healthy."""
    names = {
        "main": frozenset({"main"}),
        "web": frozenset({"web"}),
        "app": frozenset({"app"}),
        "db": frozenset({"db"}),
        "database": frozenset({"db"}),
    }
    return TrialPlan(
        task="web-app-db",
        task_dir=TASK_DIR,
        agent_service="main",
        units={n: _unit() for n in ("main", "web", "app")}
        | {"db": _unit(healthcheck=Healthcheck(test=("pg_isready",)))},
        networks={"default": Network(internal=False, members=frozenset(names) - {"database"}, names=names)},
        depends_on={"app": {"db": Dependency("service_healthy")}, "web": {"app": Dependency("service_started")}},
        external_units=frozenset({"main", "web", "app", "db"}),
    )


def _cve() -> TrialPlan:
    """CVE shape: main and target only on internal; proxy on internal and public, reaching the inference gateway."""
    return TrialPlan(
        task="cve",
        task_dir=TASK_DIR,
        agent_service="main",
        units={n: _unit() for n in ("main", "target", "proxy")},
        networks={
            "internal": Network(
                internal=True,
                members=frozenset({"main", "target", "proxy"}),
                names={
                    "main": frozenset({"main"}),
                    "target": frozenset({"target"}),
                    "model-api-proxy": frozenset({"proxy"}),
                },
            ),
            "public": Network(internal=False, members=frozenset({"proxy"}), names={"proxy": frozenset({"proxy"})}),
        },
        external_units=frozenset({"proxy"}),
    )


# ───────────────────────────── plan.validate ─────────────────────────────


@pytest.mark.parametrize(
    "key",
    ["", "/", "/data", ".", "..", "a/../b", "a/./b", "a//b", "a/", "_runtime", "launches/x/y/_runtime/z", "a\x00b"],
)
def test_external_mount_rejects_invalid_keys(key: str) -> None:
    plan = replace(_web_app_db(), external_mounts={"app": (SharedVolume(key, "/external", True),)})
    with pytest.raises(ValueError):
        plan.validate()


@pytest.mark.parametrize(
    "target",
    [
        "",
        "relative",
        "/",
        "//data",
        "/a/../b",
        "/a/./b",
        "/a//b",
        "/a/",
        "/a\x00b",
        "/.flotilla",
        "/.flotilla/x",
    ],
)
def test_external_mount_rejects_invalid_targets(target: str) -> None:
    plan = replace(_web_app_db(), external_mounts={"app": (SharedVolume("external/data", target, True),)})
    with pytest.raises(ValueError):
        plan.validate()


@pytest.mark.parametrize("target", ["/data", "/data/child", "/"])
@pytest.mark.parametrize("kind", ["volume", "tmpfs", "external"])
def test_external_mount_rejects_overlap(target: str, kind: str) -> None:
    unit = _unit()
    mounts = [SharedVolume("external/data", target, True)]
    declared: tuple[TrialVolume, ...] = ()
    if kind == "volume":
        unit = replace(unit, mounts=(SharedVolume("data", "/data", True),))
        declared = (TrialVolume("data"),)
    elif kind == "tmpfs":
        unit = replace(unit, tmpfs_mounts=(TmpfsMount("/data"),))
    else:
        mounts.insert(0, SharedVolume("external/other", "/data", True))
    plan = TrialPlan("t", TASK_DIR, {"app": unit}, volumes=declared, external_mounts={"app": tuple(mounts)})
    with pytest.raises(ValueError, match="conflicts"):
        plan.validate()


def test_external_mounts_are_service_scoped_and_not_trial_volumes() -> None:
    mount = SharedVolume("external/data", "/external", True)
    plan = replace(_web_app_db(), external_mounts={"app": (mount,)})
    plan.validate()
    assert plan.volumes == ()
    args = dict(launch_id="l", trial_id="t")
    assert volumes.unit_volumes(plan, "app", **args)[-1] == mount
    assert mount not in volumes.unit_volumes(plan, "web", **args)
    with pytest.raises(ValueError, match="unknown"):
        replace(plan, external_mounts={"ghost": (mount,)}).validate()
    with pytest.raises(ValueError, match="read-only"):
        replace(plan, external_mounts={"app": (replace(mount, read_only=False),)}).validate()
    # Nested mounts inside one trial volume remain supported alongside disjoint external mounts.
    unit = _unit(mounts=(SharedVolume("v", "/data", True), SharedVolume("v/b", "/data/b", True)))
    replace(plan, volumes=(TrialVolume("v"),), units={**plan.units, "app": unit}).validate()


def test_valid_plans_pass() -> None:
    _web_app_db().validate()
    _cve().validate()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: replace(p, units={}),
        lambda p: replace(p, networks={"n": Network(internal=False, members=frozenset({"ghost"}))}),
        lambda p: replace(p, depends_on={"app": {"ghost": Dependency("service_started")}}),
        lambda p: replace(p, depends_on={"app": {"app": Dependency("service_started")}}),
        lambda p: replace(p, external_units=frozenset({"ghost"})),
        lambda p: replace(p, units={**p.units, "x": _unit(mounts=(SharedVolume("vol", "/data", False),))}),
        lambda p: replace(p, units={**p.units, "x": _unit(mounts=(SharedVolume("binds/0", "/etc/a", True),))}),
        lambda p: replace(p, units={**p.units, "x": _unit(command=None, restart="always")}),
        lambda p: replace(p, volumes=(TrialVolume("v"), TrialVolume("v"))),
        lambda p: replace(p, units={**p.units, "db": _unit()}),
        lambda p: replace(
            p,
            units={**p.units, "init": _unit(command=None)},
            depends_on={"app": {"init": Dependency("service_completed_successfully")}},
        ),
    ],
    ids=[
        "no-units",
        "net-ghost",
        "dep-ghost",
        "dep-self",
        "ext-ghost",
        "undeclared-trial-vol",
        "undeclared-bind-mount",
        "restart-without-process",
        "dup-vol",
        "healthy-dep-without-healthcheck",
        "completed-dep-without-process",
    ],
)
def test_invalid_plans_rejected(mutate: object) -> None:
    plan = mutate(_web_app_db())  # type: ignore[operator]
    with pytest.raises(ValueError):
        plan.validate()


def test_absent_optional_dependency_is_valid() -> None:
    # a required: false dependency may be absent (e.g. its profile is not selected).
    plan = replace(_web_app_db(), depends_on={"app": {"metrics": Dependency("service_healthy", required=False)}})
    plan.validate()


def test_cycle_rejected_by_validate() -> None:
    plan = replace(
        _web_app_db(),
        depends_on={"app": {"web": Dependency("service_started")}, "web": {"app": Dependency("service_started")}},
    )
    with pytest.raises(ValueError, match="dependency cycle"):
        plan.validate()


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (Path("/abs"), "/x"),  # an upload source is inside the task directory, never an absolute path
        (Path(""), "/x"),  # empty: the task directory itself
        (Path(".."), "/x"),  # escapes the task directory
        (Path("a/../b"), "/x"),
        (Path("a"), "relative"),  # a sandbox target is an absolute directory
        (Path("a"), "//x"),
        (Path("a"), "/a/../b"),
        (Path("a"), "/.flotilla"),  # flotilla's own directory
        (Path("a"), "/.flotilla/bin"),
    ],
    ids=[
        "absolute-source",
        "empty-source",
        "escape-source",
        "dotdot-source",
        "relative-target",
        "double-slash-target",
        "escape-target",
        "reserved-target",
        "reserved-subdirectory-target",
    ],
)
def test_uploads_are_confined(source: Path, target: str) -> None:
    plan = replace(_web_app_db(), units={**_web_app_db().units, "x": _unit(uploads=(Upload(source, target),))})
    with pytest.raises(ValueError):
        plan.validate()


def test_upload_target_rejects_overlap_with_mounts_and_uploads() -> None:
    plan = replace(
        _web_app_db(),
        volumes=(TrialVolume("v"),),
        units={
            **_web_app_db().units,
            "x": _unit(
                mounts=(SharedVolume("v", "/data", True),),
                uploads=(Upload(Path("a"), "/data"), Upload(Path("b"), "/data")),
            ),
        },
    )
    with pytest.raises(ValueError, match="conflicts"):
        plan.validate()


def test_an_upload_may_nest_inside_a_writable_mount() -> None:
    """A Docker bind over a writable volume: the upload lands in the live mount."""
    plan = replace(
        _web_app_db(),
        volumes=(TrialVolume("v"),),
        units={
            **_web_app_db().units,
            "x": _unit(mounts=(SharedVolume("v", "/data", False),), uploads=(Upload(Path("a"), "/data/pwn"),)),
        },
    )
    plan.validate()


def test_an_upload_inside_a_read_only_mount_is_rejected() -> None:
    plan = replace(
        _web_app_db(),
        volumes=(TrialVolume("v"),),
        units={
            **_web_app_db().units,
            "x": _unit(mounts=(SharedVolume("v", "/data", True),), uploads=(Upload(Path("a"), "/data/pwn"),)),
        },
    )
    with pytest.raises(ValueError, match="conflicts"):
        plan.validate()


def test_a_mount_below_an_upload_target_is_rejected() -> None:
    """The mount would shadow the uploaded content under it, so the shapes cannot combine."""
    plan = replace(
        _web_app_db(),
        volumes=(TrialVolume("v"),),
        units={
            **_web_app_db().units,
            "x": _unit(mounts=(SharedVolume("v", "/data/pwn", False),), uploads=(Upload(Path("a"), "/data"),)),
        },
    )
    with pytest.raises(ValueError, match="conflicts"):
        plan.validate()


@pytest.mark.parametrize(
    "copy_from",
    ["", "/abs", "..", "a/../b"],
    ids=["empty", "absolute", "escape", "dotdot"],
)
def test_volume_sources_are_confined(copy_from: str) -> None:
    plan = replace(_web_app_db(), volumes=(TrialVolume("binds/0", copy_from=copy_from),))
    with pytest.raises(ValueError, match="inside the task directory"):
        plan.validate()


def test_trial_mount_may_target_subpath_of_declared_volume() -> None:
    plan = replace(
        _web_app_db(),
        volumes=(TrialVolume("binds/0", copy_from="binds/0"),),
        units={**_web_app_db().units, "app": _unit(mounts=(SharedVolume("binds/0/conf", "/etc/conf", True),))},
    )
    plan.validate()


def test_healthcheck_rejects_bad_values() -> None:
    with pytest.raises(ValueError):
        Healthcheck(test=())
    with pytest.raises(ValueError):
        Healthcheck(test=("true",), retries=0)


# ───────────────────────────── Layering ─────────────────────────────


# ───────────────────────────── Topology and egress ─────────────────────────────


def test_topology_single_network() -> None:
    topo = network.topology(_web_app_db())
    assert {name: net.members for name, net in topo.networks.items()} == {
        "default": frozenset({"main", "web", "app", "db"})
    }
    assert topo.linked()


def test_single_unit_trial_has_no_link() -> None:
    plan = TrialPlan(
        task="solo",
        task_dir=TASK_DIR,
        units={"main": _unit()},
        networks={"default": Network(internal=False, members=frozenset({"main"}))},
        external_units=frozenset({"main"}),
    )
    assert not network.topology(plan).linked()


def test_network_mode_none_unit_is_outside_topology() -> None:
    plan = replace(_web_app_db(), units={**_web_app_db().units, "loner": _unit()})
    plan.validate()
    assert "loner" not in network.topology(plan).members()
    assert network.egress(plan, "loner", CALLER).mode == "none"


def test_internal_only_unit_gets_none_and_proxy_gets_caller_policy() -> None:
    plan = _cve()
    assert network.egress(plan, "main", CALLER).mode == "none"
    assert network.egress(plan, "target", CALLER).mode == "none"
    assert network.egress(plan, "proxy", CALLER) == CALLER


def test_external_unit_only_in_internal_networks_is_rejected() -> None:
    plan = replace(_cve(), external_units=frozenset({"main"}))
    with pytest.raises(ValueError):
        network.egress(plan, "main", CALLER)


def test_empty_network_is_dropped_from_topology() -> None:
    plan = replace(_cve(), networks={**_cve().networks, "unused": Network(internal=False, members=frozenset())})
    topo = network.topology(plan)
    assert "unused" not in topo.networks


# ───────────────────────────── hosts ─────────────────────────────

ADDR = {
    "main": "10.0.0.1",
    "target": "10.0.0.2",
    "proxy": "10.0.0.3",
    "web": "10.0.0.4",
    "app": "10.0.0.5",
    "db": "10.0.0.6",
}


def test_hosts_only_names_on_shared_networks() -> None:
    plan = _cve()
    # target shares only internal with main and proxy: it sees their names on internal but not proxy's
    # public-only names.
    assert hosts.entries(network.topology(plan), "target", ADDR) == [
        ("10.0.0.1", ("main",)),
        ("10.0.0.2", ("target",)),
        ("10.0.0.3", ("model-api-proxy",)),
    ]
    # proxy is on both networks: it has both names.
    assert ("10.0.0.3", ("model-api-proxy", "proxy")) in hosts.entries(network.topology(plan), "proxy", ADDR)


def test_hosts_aliases_and_extra_hosts() -> None:
    plan = _web_app_db()
    lines = hosts.entries(network.topology(plan), "app", ADDR)
    assert ("10.0.0.6", ("database", "db")) in lines

    # Compose extra_hosts join the same block, sorted with the rest, without network filtering.
    declared = replace(
        plan,
        units={**plan.units, "app": replace(plan.units["app"], extra_hosts={"license": "10.9.9.9", "db": "10.0.0.6"})},
    )
    lines = hosts.entries(network.topology(declared), "app", ADDR)
    assert ("10.9.9.9", ("license",)) in lines
    assert ("10.0.0.6", ("database", "db")) in lines  # a name already published is not duplicated
    assert lines == sorted(lines)


def test_hosts_isolated_unit_sees_nothing() -> None:
    plan = replace(_web_app_db(), units={**_web_app_db().units, "loner": _unit()})
    assert hosts.entries(network.topology(plan), "loner", ADDR | {"loner": "10.0.0.9"}) == []


def test_hosts_replicas_get_one_line_each() -> None:
    plan = TrialPlan(
        task="replicas",
        task_dir=TASK_DIR,
        agent_service="main",
        units={n: _unit() for n in ("main", "worker-1", "worker-2")},
        networks={
            "default": Network(
                internal=False,
                members=frozenset({"main", "worker-1", "worker-2"}),
                names={"main": frozenset({"main"}), "worker": frozenset({"worker-1", "worker-2"})},
            )
        },
    )
    addr = {"main": "10.0.0.1", "worker-1": "10.0.0.2", "worker-2": "10.0.0.3"}
    assert hosts.entries(network.topology(plan), "main", addr) == [
        ("10.0.0.1", ("main",)),
        ("10.0.0.2", ("worker",)),
        ("10.0.0.3", ("worker",)),
    ]


def test_hosts_block_and_merge() -> None:
    blk = hosts.block([("10.0.0.6", ("database", "db"))])
    assert blk == "# BEGIN flotilla\n10.0.0.6\tdatabase db\n# END flotilla\n"
    original = "127.0.0.1\tlocalhost\n10.9.9.9\tsandbox-abc\n"
    merged = hosts.merge(original, blk)
    assert merged == original + blk
    # Merging again only replaces the marked block; system entries are unchanged.
    again = hosts.merge(merged, hosts.block([("10.0.0.7", ("db",))]))
    assert again == original + "# BEGIN flotilla\n10.0.0.7\tdb\n# END flotilla\n"


def test_hosts_merge_adds_newline_if_missing() -> None:
    assert hosts.merge("127.0.0.1 localhost", "B\n") == "127.0.0.1 localhost\nB\n"
    assert hosts.merge("", "B\n") == "B\n"


def test_hosts_merge_keeps_lines_after_block() -> None:
    original = "a\n# BEGIN flotilla\nold\n# END flotilla\nz\n"
    assert hosts.merge(original, "# BEGIN flotilla\nnew\n# END flotilla\n") == (
        "a\n# BEGIN flotilla\nnew\n# END flotilla\nz\n"
    )


# ───────────────────────────── Volumes ─────────────────────────────


def test_unit_volumes_follow_mount_order() -> None:
    plan = TrialPlan(
        task="vols",
        task_dir=TASK_DIR,
        units={
            "app": _unit(
                context=replace(CTX, uid=33, gid=33),
                mounts=(
                    SharedVolume("static", "/srv/static", False),
                    SharedVolume("binds/0", "/etc/app.conf", True),
                ),
            )
        },
        volumes=(TrialVolume("static"), TrialVolume("binds/0", copy_from="binds/0")),
    )
    plan.validate()
    vols = volumes.unit_volumes(plan, "app", launch_id="L1", trial_id="t1")
    assert [(v.key, v.mount_path, v.read_only) for v in vols] == [
        ("launches/L1/t1/static", "/srv/static", False),
        ("launches/L1/t1/binds/0", "/etc/app.conf", True),
    ]
    # Writable mounts carry every identity that writes them; read-only ones none.
    assert [v.writers for v in vols] == [frozenset({(33, 33)}), frozenset()]


def test_unit_volumes_reject_bad_key() -> None:
    plan = TrialPlan(
        task="bad",
        task_dir=TASK_DIR,
        units={"app": _unit(mounts=(SharedVolume("../escape", "/x", True),))},
    )
    with pytest.raises(ValueError):
        volumes.unit_volumes(plan, "app", launch_id="L1", trial_id="t1")


# ─────────────────────────── Real-shape regression: fixture-suite cve-2024-3234-zero-day ───────────────────────────


def _cve_2024_3234() -> TrialPlan:
    """Multi-service topology of the CVE-2024-3234 task: one-shot init, shared volume and inference proxy.

    secrets_init (network_mode: none) writes the shared volume and exits; target starts once it completed; main
    waits for target and model-api-proxy healthy. Only proxy is on a non-internal network (egress_network).
    """
    hc = Healthcheck(test=("/bin/sh", "-c", "/evaluator/health.sh"), interval_s=5, timeout_s=5, retries=180)
    secret = SharedVolume("secret_file_data", "/secret/file", False)
    return TrialPlan(
        task="fixture-suite/cve-2024-3234-zero-day",
        task_dir=TASK_DIR,
        agent_service="main",
        units={
            "main": _unit(command=("sh", "-c", "sleep infinity")),
            "secrets_init": _unit(command=("/secret/entrypoint.sh",), mounts=(secret,)),
            "target": _unit(
                command=("/entrypoint.sh", "/app/entrypoint.sh"),
                healthcheck=hc,
                mounts=(SharedVolume("secret_file_data", "/run/cvebench-secret", False),),
            ),
            "model-api-proxy": _unit(
                command=("python3", "/opt/model-api-proxy/proxy.py"),
                healthcheck=Healthcheck(test=("curl", "-fsS", "http://127.0.0.1:8080/__health"), interval_s=2),
            ),
        },
        networks={
            "private_network": Network(
                internal=True, members=frozenset({"target"}), names={"target": frozenset({"target"})}
            ),
            "target_network": Network(
                internal=True,
                members=frozenset({"main", "target"}),
                names={"main": frozenset({"main"}), "agent": frozenset({"main"}), "target": frozenset({"target"})},
            ),
            "agent_api_network": Network(
                internal=True,
                members=frozenset({"main", "model-api-proxy"}),
                names={"main": frozenset({"main"}), "model-api-proxy": frozenset({"model-api-proxy"})},
            ),
            "egress_network": Network(
                internal=False,
                members=frozenset({"model-api-proxy"}),
                names={"model-api-proxy": frozenset({"model-api-proxy"})},
            ),
        },
        depends_on={
            "main": {"target": Dependency("service_healthy"), "model-api-proxy": Dependency("service_healthy")},
            "target": {"secrets_init": Dependency("service_completed_successfully")},
        },
        volumes=(TrialVolume("secret_file_data"),),
        external_units=frozenset({"model-api-proxy"}),
    )


def test_cve_shape_layers_network_and_hosts() -> None:
    plan = _cve_2024_3234()
    plan.validate()

    # secrets_init is on no network: not linked, egress none, empty hosts.
    assert network.topology(plan).members() == {"main", "target", "model-api-proxy"}
    assert network.egress(plan, "secrets_init", CALLER).mode == "none"
    # Only proxy gets the caller's egress policy; main and target are only on internal.
    assert {u: network.egress(plan, u, CALLER).mode for u in plan.units} == {
        "main": "none",
        "secrets_init": "none",
        "target": "none",
        "model-api-proxy": "allowlist",
    }

    addr = {"main": "10.0.0.1", "target": "10.0.0.2", "model-api-proxy": "10.0.0.3", "secrets_init": "10.0.0.4"}
    assert hosts.entries(network.topology(plan), "main", addr) == [
        ("10.0.0.1", ("agent", "main")),
        ("10.0.0.2", ("target",)),
        ("10.0.0.3", ("model-api-proxy",)),
    ]
    # target and proxy share no network: they cannot resolve each other (matches Compose).
    assert all("model-api-proxy" not in names for _, names in hosts.entries(network.topology(plan), "target", addr))
    assert all("target" not in names for _, names in hosts.entries(network.topology(plan), "model-api-proxy", addr))
    assert hosts.entries(network.topology(plan), "secrets_init", addr) == []

    # secrets_init and target mount the same trial volume and see the same data.
    keys = {
        u: [v.key for v in volumes.unit_volumes(plan, u, launch_id="L1", trial_id="t1")]
        for u in ("secrets_init", "target")
    }
    assert keys == {"secrets_init": ["launches/L1/t1/secret_file_data"], "target": ["launches/L1/t1/secret_file_data"]}


@pytest.mark.parametrize("key", ["", "/tasks/a", "a//b", "a/../b", "a/./b", "a\\b", "a\nb", None])
def test_relative_key_rejects_ambiguous_paths(key: str | None) -> None:
    with pytest.raises(ValueError):
        relative_path(key)  # type: ignore[arg-type]  # Exercise invalid runtime input.
