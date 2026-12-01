"""Unit tests for `Trial`: stage order, link skipped for single service, recreate before wire, hosts, per-stage
deadlines and error attribution."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from flotilla.core import labels
from flotilla.core.deletion import Deleter
from flotilla.core.reaper import Reaper, ReaperSettings
from flotilla.core.storage_sandbox import StorageSandboxSettings
from flotilla.core.trial import RECREATE_DELAYS_S, Trial, TrialSettings
from flotilla.core.volumes import FRAMEWORK_TMPFS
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
from flotilla.platform.base import (
    ErrorCategory,
    ExecAttempt,
    ExecOutcomeUnknown,
    ExecResult,
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    InstanceSpec,
    InstanceState,
    InstanceStatus,
    ProcessSpec,
    Resources,
    SharedVolume,
    TmpfsMount,
    Topology,
)
from flotilla.platform.sandbox_root import BUSYBOX, busybox_binary
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree

CTX = ExecContext(env={"PATH": "/usr/bin:/bin"}, uid=0, gid=0, cwd="/")
SETTINGS = TrialSettings(
    external=ExternalPolicy(mode="any"), storage=StorageSandboxSettings(image="storage@sha256:abc")
)
SYSTEM_HOSTS = b"127.0.0.1\tlocalhost\n10.99.0.1\tsandbox-host\n"


def _unit(**kw: object) -> Unit:
    base = Unit(image="x@sha256:1", resources=Resources(cpu="1", memory="1Gi"), context=CTX, command=("serve",))
    return replace(base, **kw)  # type: ignore[arg-type]


def _three() -> TrialPlan:
    names = {"main": frozenset({"main"}), "app": frozenset({"app"}), "db": frozenset({"db"})}
    return TrialPlan(
        task="web-app-db",
        task_dir=Path("/task"),
        agent_service="main",
        units={"main": _unit(), "app": _unit(), "db": _unit(healthcheck=Healthcheck(test=("check",), interval_s=2))},
        networks={"default": Network(internal=False, members=frozenset(names), names=names)},
        depends_on={"app": {"db": Dependency("service_healthy")}},
        external_units=frozenset(names),
    )


class Shell:
    """exec handler: commands whose operand lies on storage mounted into the instance (a unit's on a mounted
    volume, a storage sandbox's) go to SharedTree; other unit commands succeed (healthchecks too). `unit_calls`
    records every command."""

    def __init__(self, platform: FakePlatform, tree: SharedTree) -> None:
        self._tree_exec = platform.exec_handler  # SharedTree already installed
        self._tree = tree
        self.unit_calls: list[tuple[str, ProcessSpec]] = []
        platform.set_exec_handler(self._exec)
        self.health = ExecResult(exit_code=0, stdout=b"", stderr=b"")

    def _exec(self, iid: str, proc: ProcessSpec) -> ExecResult:
        self.unit_calls.append((iid, proc))
        if self._tree.resolve(iid, proc.argv[-1]) is not None:
            return self._tree_exec(iid, proc)
        if proc.argv == ("check",):
            return self.health
        return ExecResult(exit_code=0, stdout=b"", stderr=b"")


LAUNCH = "L1"


@pytest.fixture
def reaper(platform: FakePlatform, clock: ManualClock) -> Reaper:
    return Reaper(platform, clock, LAUNCH, Deleter(platform, clock), ReaperSettings())


@pytest.fixture
def shell(platform: FakePlatform, tree: SharedTree) -> Shell:
    return Shell(platform, tree)


def _new_trial(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, plan: TrialPlan, settings: TrialSettings = SETTINGS
) -> Trial:
    reaper.track("t1")
    return Trial(platform, clock, LAUNCH, reaper, plan, "t1", settings)


def _seed_hosts(platform: FakePlatform) -> None:
    """The /etc/hosts the platform presets on every new instance."""
    platform.initial_files["/etc/hosts"] = SYSTEM_HOSTS


# ───────────────────────────── Happy path ─────────────────────────────


@pytest.mark.asyncio
async def test_three_unit_trial_reaches_ready(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    trial = _new_trial(platform, clock, reaper, _three())
    ready = await clock.run(trial.start())
    assert set(ready.handles) == {"main", "app", "db"}
    assert set(ready.pids) == {"main", "app", "db"}
    assert set(ready.timings) == {"create", "address", "hosts", "wire", "start"}
    assert not ready.recreated
    # One link, members are all units, topology is the default network.
    assert platform.calls["link"] == 1
    topo = platform.topology_of(ready.handles["db"].iid)
    assert topo == Topology(networks={"default": frozenset({"main", "app", "db"})})
    # A normal trial does not list by label: only a create of unknown outcome does.
    lists_before_release = platform.calls["list"]
    reaper.release("t1")
    await clock.run(reaper.close())
    assert platform.calls["list"] == lists_before_release


@pytest.mark.asyncio
async def test_readonly_root_gets_the_framework_tmpfs_and_busybox_on_every_attempt(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    shell: Shell,
    tree: SharedTree,
) -> None:
    _seed_hosts(platform)
    platform.caps = replace(platform.caps, readonly_rootfs=True, native_tmpfs=True)
    main = _unit(readonly_rootfs=True, tmpfs_mounts=(TmpfsMount("/tmp"),), context=replace(CTX, uid=1000, gid=1001))
    plan = TrialPlan("ro", Path("/task"), {"main": main})
    attempts: list[InstanceSpec] = []

    def fail_first(iid: str, spec: InstanceSpec) -> None:
        attempts.append(spec)
        if len(attempts) == 1:
            platform.set_status(iid, InstanceStatus.TERMINAL, reason="Failed")

    platform.on_create = fail_first
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert ready.recreated == {"main"} and len(attempts) == 2
    assert all(spec.readonly_rootfs and not spec.mounts for spec in attempts)
    assert all(spec.tmpfs_mounts == (*main.tmpfs_mounts, FRAMEWORK_TMPFS) for spec in attempts)
    assert FRAMEWORK_TMPFS.mount_path == "/.flotilla" and FRAMEWORK_TMPFS.mode == 0o1777
    handle = ready.handles["main"]
    assert platform.file(handle.iid, BUSYBOX) == busybox_binary()  # written again into the replacement
    with pytest.raises(FlotillaError, match="read-only"):
        await platform.write_file(handle, "/root-write", b"no", mode=0o600, uid=0, gid=0)
    await platform.write_file(handle, "/tmp/works", b"yes", mode=0o600, uid=1000, gid=1001)
    assert await platform.read_file(handle, "/tmp/works") == b"yes"
    await platform.write_file(handle, "/.flotilla/scratch.tar", b"yes", mode=0o600, uid=1000, gid=1001)
    process = platform.process_spec(handle.iid, ready.pids["main"])
    assert process.argv == ("serve",)  # the unit command itself; no wrapper, no log file
    assert process.uid == 1000 and process.gid == 1001 and process.env == CTX.env
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not any(d.startswith("launches/L1/t1") for d in tree.dirs)  # a read-only root needs no shared storage


@pytest.mark.asyncio
async def test_filesystem_readiness_rejection_does_not_retry_or_leak_adopted_instance(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    shell: Shell,
    tree: SharedTree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform.caps = replace(platform.caps, readonly_rootfs=True)
    plan = TrialPlan("ro", Path("/task"), {"main": _unit(readonly_rootfs=True)})
    original = platform.get

    async def reject(iid: str) -> InstanceState:
        state = await original(iid)
        if platform.spec_of(iid).readonly_rootfs:
            raise FlotillaError("effective filesystem mismatch", category=ErrorCategory.INVALID, retryable=False)
        return state

    monkeypatch.setattr(platform, "get", reject)
    creates = platform.calls["create"]
    trial = _new_trial(platform, clock, reaper, plan)
    with pytest.raises(FlotillaError, match="effective filesystem"):
        await clock.run(trial.start())
    assert platform.calls["create"] == creates + 1
    assert len(trial.handles) == 1
    assert not shell.unit_calls
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not platform.iids()
    assert not any(d.startswith("launches/L1/t1") for d in tree.dirs)


@pytest.mark.asyncio
async def test_spec_has_placeholder_entrypoint_labels_and_policy(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    ready = await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    spec = platform.spec_of(ready.handles["app"].iid)
    assert spec.entrypoint == ("tail", "-f", "/dev/null")
    assert spec.labels[labels.TRIAL] == "t1" and spec.labels[labels.UNIT] == "app"
    assert spec.labels[labels.ROLE] == labels.ROLE_UNIT and spec.labels[labels.LAUNCH] == "L1"
    assert spec.mounts == () and spec.tmpfs_mounts == ()
    assert spec.external.mode == "any"
    assert spec.timeout_seconds == min(SETTINGS.ttl_s, platform.caps.max_ttl_seconds or SETTINGS.ttl_s)


@pytest.mark.asyncio
async def test_hosts_block_written_and_system_entries_kept(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    ready = await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    content = (platform.file(ready.handles["main"].iid, "/etc/hosts") or b"").decode()
    assert content.startswith(SYSTEM_HOSTS.decode())
    for unit in ("main", "app", "db"):
        assert f"{ready.addresses[unit]}\t{unit}\n" in content


@pytest.mark.asyncio
async def test_declared_extra_hosts_reach_the_sandbox_hosts_file(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    base = _three()
    main = replace(base.units["main"], extra_hosts={"license": "10.9.9.9"})
    plan = replace(base, units={**base.units, "main": main})
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    content = (platform.file(ready.handles["main"].iid, "/etc/hosts") or b"").decode()
    assert "10.9.9.9\tlicense\n" in content
    peers = (platform.file(ready.handles["db"].iid, "/etc/hosts") or b"").decode()
    assert "license" not in peers  # declared by main, written only for main


@pytest.mark.asyncio
async def test_business_starts_only_after_wire_and_hosts(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # PRD N1: main processes start only after the topology is in effect and hosts are written.
    _seed_hosts(platform)
    order: list[str] = []
    for name in ("link", "write_file", "start_process"):
        original = getattr(platform, name)

        async def wrapped(*a: object, _orig: object = original, _name: str = name, **kw: object) -> object:
            order.append(_name)
            return await _orig(*a, **kw)  # type: ignore[operator]

        monkeypatch.setattr(platform, name, wrapped)
    await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    first_start = order.index("start_process")
    assert order.index("link") < first_start
    # BusyBox and the hosts file per unit.
    assert order.count("write_file") == 6 and all(i < first_start for i, op in enumerate(order) if op == "write_file")


@pytest.mark.asyncio
async def test_busybox_is_written_into_each_unit_before_its_first_command(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two file-interface requests per unit, as root: `/.flotilla/bin`, then the packaged binary at mode 0755."""
    _seed_hosts(platform)
    requests: list[tuple[str, str, str, int, int, int]] = []
    make_dir, write_file, execute = platform.make_dir, platform.write_file, platform.exec

    async def record_dir(handle: InstanceHandle, path: str, *, mode: int, uid: int, gid: int) -> None:
        requests.append(("make_dir", handle.iid, path, mode, uid, gid))
        await make_dir(handle, path, mode=mode, uid=uid, gid=gid)

    async def record_write(handle: InstanceHandle, path: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        if path == BUSYBOX:
            assert data == busybox_binary()
            requests.append(("write_file", handle.iid, path, mode, uid, gid))
        await write_file(handle, path, data, mode=mode, uid=uid, gid=gid)

    async def record_exec(
        handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None
    ) -> ExecResult:
        requests.append(("exec", handle.iid, proc.argv[0], 0, 0, 0))
        return await execute(handle, proc, attempt=attempt)

    monkeypatch.setattr(platform, "make_dir", record_dir)
    monkeypatch.setattr(platform, "write_file", record_write)
    monkeypatch.setattr(platform, "exec", record_exec)
    ready = await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    for handle in ready.handles.values():
        mine = [r for r in requests if r[1] == handle.iid]
        assert mine[:2] == [
            ("make_dir", handle.iid, "/.flotilla/bin", 0o755, 0, 0),
            ("write_file", handle.iid, BUSYBOX, 0o755, 0, 0),
        ]
        assert platform.file(handle.iid, BUSYBOX) == busybox_binary()


@pytest.mark.asyncio
async def test_single_unit_trial_skips_link(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    plan = TrialPlan(
        task="solo",
        task_dir=Path("/task"),
        units={"main": _unit()},
        networks={"default": Network(internal=False, members=frozenset({"main"}), names={"main": frozenset({"main"})})},
        external_units=frozenset({"main"}),
    )
    resolved = platform.calls["internal_address"]
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert platform.calls["link"] == 0
    assert "wire" not in ready.timings
    # No peer to look up: the address round-trip and the hosts write are skipped, so a backend
    # without an internal address per sandbox runs single-service trials.
    assert "address" not in ready.timings and "hosts" not in ready.timings
    assert not ready.addresses and platform.calls["internal_address"] == resolved
    assert platform.spec_of(ready.handles["main"].iid).group is None  # no networking, no group


@pytest.mark.asyncio
async def test_single_unit_with_extra_hosts_still_writes_declared_entries(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    plan = TrialPlan(
        task="solo-hosts",
        task_dir=Path("/task"),
        units={"main": _unit(extra_hosts={"license": "10.9.9.9"})},
        networks={"default": Network(internal=False, members=frozenset({"main"}), names={"main": frozenset({"main"})})},
        external_units=frozenset({"main"}),
    )
    resolved = platform.calls["internal_address"]
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert "hosts" in ready.timings and "address" not in ready.timings
    assert platform.calls["internal_address"] == resolved
    content = (platform.file(ready.handles["main"].iid, "/etc/hosts") or b"").decode()
    assert "10.9.9.9\tlicense\n" in content
    assert "\tmain\n" not in content  # own name unresolved: left to platform DNS, not written


@pytest.mark.asyncio
async def test_linked_units_share_one_group_per_trial(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    ready = await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    groups = {platform.spec_of(h.iid).group for h in ready.handles.values()}
    assert len(groups) == 1 and None not in groups
    reaper.track("t2")
    other = await clock.run(Trial(platform, clock, LAUNCH, reaper, _three(), "t2", SETTINGS).start())
    assert platform.spec_of(other.handles["main"].iid).group not in groups  # one group per trial


# ───────────────────────────── prepare ─────────────────────────────

BASE = "launches/L1/t1"


def _as(uid: int, gid: int) -> ExecContext:
    return replace(CTX, uid=uid, gid=gid)


def _with_shared_volume(**units: Unit) -> TrialPlan:
    """`_three()` with trial volume `shared`; the given units replace theirs."""
    return replace(_three(), volumes=(TrialVolume("shared"),), units={**_three().units, **units})


def _refusing_root(platform: FakePlatform, tree: SharedTree, match: Callable[[InstanceSpec], bool]) -> None:
    """Every instance `match` accepts gets a root that cannot change ownership on storage, as a privileged
    runtime unit's cannot."""

    def on_create(iid: str, spec: InstanceSpec) -> None:
        if match(spec):
            tree.refuse_ownership.add(iid)

    platform.on_create = on_create


def _ownership_changes(shell: Shell) -> list[tuple[str, ProcessSpec]]:
    """The ownership changes units and storage sandboxes were asked for, in issue order."""
    return [(iid, proc) for iid, proc in shell.unit_calls if "chown" in proc.argv]


def _opened(tree: SharedTree) -> list[str]:
    return [e[len("open ") :] for e in tree.events if e.startswith("open ")]


@pytest.mark.asyncio
async def test_prepare_gives_undeclared_volumes_their_first_writer_as_owner(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    tree: SharedTree,
    shell: Shell,
    tmp_path: Path,
) -> None:
    """The platform made the directories root's: the first writer's root changes that, through its BusyBox, and
    the content is then written file by file as that writer. No instance besides the units is involved."""
    _seed_hosts(platform)
    conf = tmp_path / "binds" / "0" / "conf.d"
    conf.mkdir(parents=True)
    conf.chmod(0o750)
    (conf / "app.conf").write_text("listen 80\n")
    (conf / "app.conf").chmod(0o640)
    (tmp_path / "binds" / "0" / "run.sh").write_text("#!/bin/sh\n")
    (tmp_path / "binds" / "0" / "run.sh").chmod(0o755)
    app = _unit(
        context=_as(1234, 2345),
        mounts=(SharedVolume("static", "/srv", False), SharedVolume("binds/0", "/etc/x", False)),
    )
    plan = replace(
        _three(),
        task_dir=tmp_path,
        volumes=(TrialVolume("static"), TrialVolume("binds/0", copy_from="binds/0"), TrialVolume("unused")),
        units={**_three().units, "app": app},
    )
    creates = platform.calls["create"]
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert platform.calls["create"] - creates == 3
    assert tree.owners[f"{BASE}/static"] == "1234:2345"
    assert tree.owners[f"{BASE}/binds/0"] == "1234:2345"
    assert tree.content(f"{BASE}/binds/0/conf.d/app.conf") == b"listen 80\n"
    assert (tree.owners[f"{BASE}/binds/0/conf.d/app.conf"], tree.modes[f"{BASE}/binds/0/conf.d/app.conf"]) == (
        "1234:2345",
        "0640",
    )
    assert (tree.modes[f"{BASE}/binds/0/conf.d"], tree.modes[f"{BASE}/binds/0/run.sh"]) == ("0750", "0755")
    assert f"{BASE}/unused" not in tree.dirs  # nothing mounts it: the platform never created it
    assert platform.file(ready.handles["app"].iid, "/etc/x/conf.d/app.conf") == b"listen 80\n"  # via its mount
    assert not any(f.endswith(".tar") for f in tree.files)
    changes = _ownership_changes(shell)
    assert [proc.argv for _, proc in changes] == [
        (BUSYBOX, "chown", "1234:2345", "--", "/srv"),
        (BUSYBOX, "chown", "1234:2345", "--", "/etc/x"),
    ]
    assert {iid for iid, _ in changes} == {ready.handles["app"].iid}
    assert not _opened(tree)  # one writer: nobody else has to write it
    reaper.release("t1")
    await clock.run(reaper.close())
    assert {"launches", f"launches/{LAUNCH}", BASE, f"{BASE}/static", f"{BASE}/binds/0"} <= tree.dirs  # for gc


@pytest.mark.asyncio
async def test_prepare_runs_no_command_when_the_platform_declared_every_mount(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, tree: SharedTree, shell: Shell
) -> None:
    """The deployment says ordinary units get their mounts declared: both writers were created with the mount
    point owned by the one identity they share, so prepare has nothing to do."""
    _seed_hosts(platform)
    platform.declared_ownership = ("ordinary",)
    plan = _with_shared_volume(
        main=_unit(context=_as(1000, 1000), mounts=(SharedVolume("shared", "/shared", False),)),
        app=_unit(context=_as(1000, 1000), mounts=(SharedVolume("shared", "/shared", False),)),
    )
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert "prepare" not in ready.timings
    assert (tree.owners[f"{BASE}/shared"], tree.modes[f"{BASE}/shared"]) == ("1000:1000", "0755")
    assert not _ownership_changes(shell) and not _opened(tree)
    reaper.release("t1")
    await clock.run(reaper.close())


@pytest.mark.asyncio
async def test_prepare_opens_a_volume_to_every_identity_when_its_writers_differ(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, tree: SharedTree, shell: Shell
) -> None:
    _seed_hosts(platform)
    plan = _with_shared_volume(
        main=_unit(context=_as(1000, 1000), mounts=(SharedVolume("shared", "/shared", False),)),
        app=_unit(context=_as(2000, 2000), mounts=(SharedVolume("shared", "/shared", False),)),
    )
    await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert tree.owners[f"{BASE}/shared"] == "1000:1000"  # the first writer in plan order owns it
    assert tree.modes[f"{BASE}/shared"] == "0777"
    assert _opened(tree) == [f"{BASE}/shared"]
    assert [proc.argv for _, proc in shell.unit_calls if "chmod" in proc.argv] == [
        (BUSYBOX, "chmod", "a+rwX", "--", "/shared")  # nothing below the top level: nothing more to open
    ]
    reaper.release("t1")
    await clock.run(reaper.close())


@pytest.mark.asyncio
async def test_prepare_leaves_execd_output_directory_alone_when_opening_a_volume(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, tree: SharedTree, shell: Shell
) -> None:
    """A unit that mounts the volume at /tmp has execd's command-output directory at its top level: opened to
    every identity, it makes execd refuse every command in that unit."""
    _seed_hosts(platform)
    tree.make_dir(f"{BASE}/shared/opensandbox-execd", 0o700, 0, 0)
    tree.make_dir(f"{BASE}/shared/data", 0o755, 0, 0)
    for key, mode in ((f"{BASE}/shared/data/note", "0600"), (f"{BASE}/shared/config.txt", "0644")):
        tree.files.add(key)
        tree.owners[key], tree.modes[key] = "0:0", mode
    plan = _with_shared_volume(
        main=_unit(context=_as(1000, 1000), mounts=(SharedVolume("shared", "/shared", False),)),
        app=_unit(context=_as(2000, 2000), mounts=(SharedVolume("shared", "/shared", False),)),
    )
    await clock.run(_new_trial(platform, clock, reaper, plan).start())
    opened = [f"{BASE}/shared", f"{BASE}/shared/config.txt", f"{BASE}/shared/data", f"{BASE}/shared/data/note"]
    assert [tree.modes[key] for key in opened] == ["0777", "0666", "0777", "0666"]
    assert tree.modes[f"{BASE}/shared/opensandbox-execd"] == "0700"
    assert [proc.argv for _, proc in shell.unit_calls if "chmod" in proc.argv] == [
        (BUSYBOX, "chmod", "a+rwX", "--", "/shared"),
        (BUSYBOX, "chmod", "-R", "a+rwX", "--", "/shared/config.txt"),
        (BUSYBOX, "chmod", "-R", "a+rwX", "--", "/shared/data"),
    ]
    reaper.release("t1")
    await clock.run(reaper.close())


@pytest.mark.asyncio
async def test_prepare_tries_ordinary_units_before_privileged_runtime_ones(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, tree: SharedTree, shell: Shell
) -> None:
    """What a privileged runtime unit's root is to storage is not assumed: the ordinary unit is asked first, and
    the volume is opened to every identity whether or not the writers share one."""
    _seed_hosts(platform)
    platform.caps = replace(platform.caps, privileged_runtime=True, devices=frozenset({"kvm"}))
    plan = replace(
        _with_shared_volume(
            app=_unit(context=_as(1000, 1000), mounts=(SharedVolume("shared", "/shared", False),)),
            main=_unit(
                privileged=True,
                devices=frozenset({"kvm"}),
                context=_as(1000, 1000),
                mounts=(SharedVolume("shared", "/shared", False), SharedVolume("ro", "/ro", True)),
            ),
        ),
        volumes=(TrialVolume("shared"), TrialVolume("ro")),
    )
    _refusing_root(platform, tree, lambda spec: spec.privileged)
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert [iid for iid, _ in _ownership_changes(shell)] == [ready.handles["app"].iid]
    assert (tree.owners[f"{BASE}/shared"], tree.modes[f"{BASE}/shared"]) == ("1000:1000", "0777")
    assert _opened(tree) == [f"{BASE}/shared"]  # the read-only mount is nobody's to write
    spec = platform.spec_of(ready.handles["main"].iid)
    assert spec.privileged and spec.devices == {"kvm"}
    reaper.release("t1")
    await clock.run(reaper.close())


@pytest.mark.asyncio
async def test_prepare_passes_over_a_unit_whose_root_cannot_change_ownership(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, tree: SharedTree, shell: Shell
) -> None:
    _seed_hosts(platform)
    plan = _with_shared_volume(
        app=_unit(context=_as(1000, 1000), mounts=(SharedVolume("shared", "/shared", False),)),
        db=_unit(
            healthcheck=Healthcheck(test=("check",), interval_s=2),
            context=_as(2000, 2000),
            mounts=(SharedVolume("shared", "/shared", False),),
        ),
    )
    _refusing_root(platform, tree, lambda spec: spec.labels.get(labels.UNIT) == "app")
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert [iid for iid, _ in _ownership_changes(shell)] == [ready.handles["app"].iid, ready.handles["db"].iid]
    assert tree.owners[f"{BASE}/shared"] == "1000:1000"  # still the first writer's identity
    assert tree.modes[f"{BASE}/shared"] == "0777"
    reaper.release("t1")
    await clock.run(reaper.close())


@pytest.mark.asyncio
async def test_prepare_falls_back_to_a_temporary_storage_sandbox(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    tree: SharedTree,
    shell: Shell,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a privileged runtime unit writes the volume and its root cannot change ownership: an ordinary
    storage sandbox is created for the work, mounts just the trial's directory, and
    is deleted as soon as the work is done."""
    _seed_hosts(platform)
    platform.caps = replace(platform.caps, privileged_runtime=True, devices=frozenset({"kvm"}))
    (tmp_path / "seed").mkdir()
    (tmp_path / "seed" / "f").write_text("x")
    plan = replace(
        _with_shared_volume(
            main=_unit(
                privileged=True,
                devices=frozenset({"kvm"}),
                context=_as(1000, 1000),
                mounts=(SharedVolume("seed", "/seed", False),),
            )
        ),
        task_dir=tmp_path,
        volumes=(TrialVolume("seed", copy_from="seed"),),
    )
    _refusing_root(platform, tree, lambda spec: spec.privileged)
    created: list[InstanceSpec] = []
    original = platform.create

    async def create(spec: InstanceSpec) -> InstanceHandle:
        handle = await original(spec)
        if spec.labels.get(labels.ROLE) == labels.ROLE_STORAGE:
            created.append(spec)
        return handle

    monkeypatch.setattr(platform, "create", create)
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    [(unit, _), (sandbox, second)] = _ownership_changes(shell)
    assert unit == ready.handles["main"].iid and sandbox not in {h.iid for h in ready.handles.values()}
    assert second.argv == ("chown", "1000:1000", "--", "/flotilla-root/seed")  # the image's own chown
    [spec] = created
    assert (spec.image, spec.entrypoint, spec.privileged, spec.devices) == (
        "storage@sha256:abc",
        ("/bin/sleep", "2147483647"),
        False,
        frozenset(),
    )
    assert spec.labels == {labels.LAUNCH: "L1", labels.TRIAL: "t1", labels.ROLE: labels.ROLE_STORAGE}
    assert spec.mounts == (SharedVolume(key=BASE, mount_path="/flotilla-root", read_only=False),)
    assert spec.external.mode == "none" and spec.timeout_seconds == 600
    assert (tree.owners[f"{BASE}/seed"], tree.modes[f"{BASE}/seed"]) == ("1000:1000", "0777")
    assert (tree.content(f"{BASE}/seed/f"), tree.owners[f"{BASE}/seed/f"]) == (b"x", "1000:1000")
    assert platform.file(ready.handles["main"].iid, "/seed/f") == b"x"
    await clock.advance(1.0)
    assert sandbox not in platform.iids()
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not platform.iids()


@pytest.mark.asyncio
async def test_prepare_copies_content_through_a_storage_sandbox_when_no_unit_writes_the_volume(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    tree: SharedTree,
    shell: Shell,
    tmp_path: Path,
) -> None:
    _seed_hosts(platform)
    (tmp_path / "seed").mkdir()
    (tmp_path / "seed" / "f").write_text("x")
    plan = replace(
        _with_shared_volume(app=_unit(mounts=(SharedVolume("seed", "/seed", True),))),
        task_dir=tmp_path,
        volumes=(TrialVolume("seed", copy_from="seed"),),
    )
    creates = platform.calls["create"]
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert platform.calls["create"] - creates == 4
    assert not _ownership_changes(shell)  # nobody writes it: there is no owner to arrange
    assert (tree.content(f"{BASE}/seed/f"), tree.owners[f"{BASE}/seed/f"]) == (b"x", "0:0")  # as root
    assert platform.file(ready.handles["app"].iid, "/seed/f") == b"x"
    reaper.release("t1")
    await clock.run(reaper.close())


@pytest.mark.asyncio
async def test_storage_sandbox_failure_is_a_prepare_infrastructure_error(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    shell: Shell,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sandbox's own failure is neither the task's nor final: retryable, at prepare; the trial's instances
    are reaped as after any failure."""
    (tmp_path / "seed").mkdir()
    plan = replace(
        _with_shared_volume(app=_unit(mounts=(SharedVolume("seed", "/seed", True),))),
        task_dir=tmp_path,
        volumes=(TrialVolume("seed", copy_from="seed"),),
    )
    _seed_hosts(platform)
    creates = platform.calls["create"]
    make_dir = platform.make_dir

    async def refusing_dir(handle: InstanceHandle, path: str, *, mode: int, uid: int, gid: int) -> None:
        if path.startswith("/flotilla-root/"):  # the storage sandbox's mount point
            raise FlotillaError("503", category=ErrorCategory.TRANSIENT, retryable=True)
        await make_dir(handle, path, mode=mode, uid=uid, gid=gid)

    monkeypatch.setattr(platform, "make_dir", refusing_dir)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert (exc.value.stage, exc.value.category, exc.value.retryable) == ("prepare", ErrorCategory.TRANSIENT, True)
    assert platform.calls["create"] - creates == 4  # the units first, then the sandbox
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not platform.iids()


@pytest.mark.asyncio
async def test_content_the_client_cannot_copy_is_the_tasks_error(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    tree: SharedTree,
    shell: Shell,
    tmp_path: Path,
) -> None:
    (tmp_path / "seed").mkdir()
    (tmp_path / "seed" / "link").symlink_to("/etc/passwd")
    plan = replace(
        _with_shared_volume(app=_unit(context=_as(1000, 1000), mounts=(SharedVolume("seed", "/seed", False),))),
        task_dir=tmp_path,
        volumes=(TrialVolume("seed", copy_from="seed"),),
    )
    with pytest.raises(FlotillaError, match="content cannot be copied") as exc:
        await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert (exc.value.stage, exc.value.category, exc.value.retryable) == ("prepare", ErrorCategory.INVALID, False)
    assert not any(f.startswith(f"{BASE}/seed/") for f in tree.files)  # nothing half-copied
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not platform.iids()


@pytest.mark.asyncio
async def test_prepare_prepares_volumes_concurrently_and_owns_them_before_copying_into_them(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    shell: Shell,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Volumes do not queue behind one another; within a volume the owner is set before content goes in."""
    _seed_hosts(platform)
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "f").write_text(name)
    plan = replace(
        _with_shared_volume(
            app=_unit(context=_as(1000, 1000), mounts=(SharedVolume("a", "/a", False),)),
            db=_unit(
                healthcheck=Healthcheck(test=("check",), interval_s=2),
                context=_as(1000, 1000),
                mounts=(SharedVolume("b", "/b", False),),
            ),
        ),
        task_dir=tmp_path,
        volumes=(TrialVolume("a", copy_from="a"), TrialVolume("b", copy_from="b")),
    )
    platform.set_latency("exec", 5.0)
    issued: list[tuple[float, str, str]] = []  # (time, operation, path) as the platform sees it
    execute, write_file = platform.exec, platform.write_file

    async def exec_(handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None) -> ExecResult:
        if proc.argv[-1] in ("/a", "/b"):
            issued.append((clock.monotonic(), "chown", proc.argv[-1]))
        return await execute(handle, proc, attempt=attempt)

    async def write(handle: InstanceHandle, path: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        issued.append((clock.monotonic(), "write", path))
        await write_file(handle, path, data, mode=mode, uid=uid, gid=gid)

    monkeypatch.setattr(platform, "exec", exec_)
    monkeypatch.setattr(platform, "write_file", write)
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert ready.timings["prepare"] == pytest.approx(5.0)  # both ownership changes at once, then the writes
    steps = [(at, op, path) for at, op, path in issued if path in ("/a", "/a/f", "/b", "/b/f")]
    began = steps[0][0]
    steps = [(at - began, op, path) for at, op, path in steps]
    assert [step for step in steps if step[2] in ("/a", "/a/f")] == [(0.0, "chown", "/a"), (5.0, "write", "/a/f")]
    assert [step for step in steps if step[2] in ("/b", "/b/f")] == [(0.0, "chown", "/b"), (5.0, "write", "/b/f")]
    reaper.release("t1")
    await clock.run(reaper.close())


# ───────────────────────────── upload ─────────────────────────────


@pytest.mark.asyncio
async def test_uploads_are_written_file_by_file_concurrently_in_plan_order(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    tree: SharedTree,
    shell: Shell,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Units upload at the same time through the file interface: no archive, no command; within a unit the
    plan's order holds. An upload into a writable mount lands on shared storage as the unit's own identity."""
    _seed_hosts(platform)
    (tmp_path / "conf.d").mkdir()
    (tmp_path / "conf.d" / "app.conf").write_text("listen 80\n")
    (tmp_path / "entry.sh").write_text("#!/bin/sh\nexec /bin/app\n")
    plan = replace(
        _three(),
        task_dir=tmp_path,
        volumes=(TrialVolume("static"),),
        units={
            **_three().units,
            "main": _unit(uploads=(Upload(Path("conf.d"), "/etc/app"), Upload(Path("entry.sh"), "/entry.sh"))),
            "app": _unit(
                context=_as(1000, 1000),
                uploads=(Upload(Path("conf.d"), "/srv/app"), Upload(Path("entry.sh"), "/entry.sh")),
                mounts=(SharedVolume("static", "/srv", False),),
            ),
        },
    )
    # Every file write costs 10s: two files on each unit, the units at the same time.
    platform.set_latency("write_file", 10.0)
    writes: list[tuple[str, str]] = []
    write_file = platform.write_file

    async def write(handle: InstanceHandle, path: str, data: bytes, *, mode: int, uid: int, gid: int) -> None:
        await write_file(handle, path, data, mode=mode, uid=uid, gid=gid)
        if path not in (BUSYBOX, "/etc/hosts"):
            writes.append((handle.iid, path))

    monkeypatch.setattr(platform, "write_file", write)
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert ready.timings["upload"] == pytest.approx(20.0)
    main, app = ready.handles["main"].iid, ready.handles["app"].iid
    # A directory source is copied into its target; a file source lands at it.
    assert [path for iid, path in writes if iid == main] == ["/etc/app/app.conf", "/entry.sh"]
    assert [path for iid, path in writes if iid == app] == ["/srv/app/app.conf", "/entry.sh"]
    assert not any("tar" in proc.argv for _, proc in shell.unit_calls)
    assert platform.file(main, "/etc/app/app.conf") == b"listen 80\n"
    assert platform.file(ready.handles["db"].iid, "/entry.sh") is None
    assert (platform.file(app, "/srv/app/app.conf"), tree.owners[f"{BASE}/static/app/app.conf"]) == (
        b"listen 80\n",
        "1000:1000",
    )
    reaper.release("t1")
    await clock.run(reaper.close())


# ───────────────────────────── create and recreate ─────────────────────────────


@pytest.mark.asyncio
async def test_unit_terminal_before_running_is_recreated_after_a_wait(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    created: list[tuple[str, float]] = []

    def fail_first_db(iid: str, spec: InstanceSpec) -> None:
        if spec.labels.get(labels.UNIT) == "db":
            created.append((iid, clock.monotonic()))
            if len(created) == 1:
                platform.set_status(iid, InstanceStatus.TERMINAL, reason="Failed")

    platform.on_create = fail_first_db
    ready = await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    assert ready.recreated == {"db"}
    assert ready.handles["db"].iid == created[1][0] != created[0][0]
    # Platform trouble comes in windows: the replacement does not land in the one that took the first instance.
    assert created[1][1] - created[0][1] >= RECREATE_DELAYS_S[0]
    assert platform.spec_of(ready.handles["db"].iid).group == platform.spec_of(ready.handles["main"].iid).group
    await clock.advance(5.0)
    assert created[0][0] not in {s.iid for s in platform.instances()}  # old instance deleted


@pytest.mark.asyncio
async def test_unit_terminal_every_time_gives_up_after_the_last_wait(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    # The trouble outlasts the waits: the last recreation's error is the trial's, and every instance is reaped.
    _seed_hosts(platform)
    created: list[str] = []

    def fail_every_db(iid: str, spec: InstanceSpec) -> None:
        if spec.labels.get(labels.UNIT) == "db":
            created.append(iid)
            platform.set_status(iid, InstanceStatus.TERMINAL, reason="Failed")

    platform.on_create = fail_every_db
    began = clock.monotonic()
    with pytest.raises(FlotillaError, match="terminated before becoming ready") as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    assert exc.value.stage == "create" and exc.value.retryable
    assert len(created) == len(RECREATE_DELAYS_S) + 1
    assert clock.monotonic() - began >= sum(RECREATE_DELAYS_S)
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not [s for s in platform.instances() if s.labels.get(labels.ROLE) == labels.ROLE_UNIT]


@pytest.mark.asyncio
async def test_unit_stuck_pending_is_replaced_after_the_pending_limit(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    # The platform never starts the first db sandbox. It is replaced after the pending limit, long before the
    # create stage would expire.
    _seed_hosts(platform)
    stuck: list[str] = []

    def stall_first_db(iid: str, spec: InstanceSpec) -> None:
        if spec.labels.get(labels.UNIT) == "db" and not stuck:
            platform.set_status(iid, InstanceStatus.PENDING)
            stuck.append(iid)

    platform.on_create = stall_first_db
    settings = replace(SETTINGS, pending_timeout_s=60.0)
    began = clock.monotonic()
    ready = await clock.run(_new_trial(platform, clock, reaper, _three(), settings).start())
    assert ready.recreated == {"db"} and ready.handles["db"].iid != stuck[0]
    assert 60.0 <= ready.timings["create"] < settings.create_timeout_s
    assert clock.monotonic() - began < settings.create_timeout_s


@pytest.mark.asyncio
async def test_every_replacement_pending_gives_up_after_the_last_wait(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    # Nothing the platform starts runs: each instance is replaced at the pending limit until the waits run out,
    # well inside a create stage budget that leaves room for them.
    platform.create_status = InstanceStatus.PENDING
    settings = replace(SETTINGS, pending_timeout_s=60.0, create_timeout_s=1800.0)
    created: list[str] = []

    def count_db(iid: str, spec: InstanceSpec) -> None:
        if spec.labels.get(labels.UNIT) == "db":
            created.append(iid)

    platform.on_create = count_db
    began = clock.monotonic()
    with pytest.raises(FlotillaError, match="still pending") as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three(), settings).start())
    assert exc.value.stage == "create" and exc.value.retryable
    assert len(created) == len(RECREATE_DELAYS_S) + 1
    assert clock.monotonic() - began < settings.create_timeout_s
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not [s for s in platform.instances() if s.labels.get(labels.ROLE) == labels.ROLE_UNIT]


@pytest.mark.asyncio
async def test_non_retryable_create_error_is_not_recreated(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    platform.inject_fault("create", FlotillaError("no image", category=ErrorCategory.IMAGE, retryable=False))
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    assert (exc.value.stage, exc.value.category) == ("create", ErrorCategory.IMAGE)


@pytest.mark.asyncio
async def test_create_timeout_reports_create_stage(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    platform.create_status = InstanceStatus.PENDING  # never RUNNING
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    assert exc.value.stage == "create" and exc.value.retryable
    # After failure, created instances are all owned by the reaper.
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not [s for s in platform.instances() if s.labels.get(labels.ROLE) == labels.ROLE_UNIT]


# ───────────────────────────── Error attribution for wire / hosts / start ─────────────────────────────


@pytest.mark.asyncio
async def test_link_rejection_is_wire_invalid(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    platform.inject_fault("link", FlotillaError("413", category=ErrorCategory.INVALID, retryable=False))
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    assert (exc.value.stage, exc.value.category) == ("wire", ErrorCategory.INVALID)
    assert platform.calls["start_process"] == 0


@pytest.mark.asyncio
async def test_link_outcome_unknown_is_wire_and_keeps_its_class(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    # The platform raises without a stage; the trial sets it on the error itself, so the class and the attributes
    # a caller distinguishes survive.
    _seed_hosts(platform)
    lost = ExecOutcomeUnknown("link outcome unknown", stdout=b"partial", command_id="c-9")
    platform.inject_fault("link", lost)
    with pytest.raises(ExecOutcomeUnknown) as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    assert exc.value is lost
    assert (lost.stage, lost.stdout, lost.command_id) == ("wire", b"partial", "c-9")
    assert platform.calls["start_process"] == 0


@pytest.mark.asyncio
async def test_link_timeout_is_wire_transient(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    platform.set_latency("link", 1000.0)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    assert (exc.value.stage, exc.value.category, exc.value.retryable) == ("wire", ErrorCategory.TRANSIENT, True)


@pytest.mark.asyncio
async def test_hosts_readback_mismatch_fails(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_hosts(platform)
    original = platform.write_file

    async def rewriting(handle, path, data, **kw):  # type: ignore[no-untyped-def]
        await original(handle, path, data + b"# platform rewrote me\n", **kw)

    monkeypatch.setattr(platform, "write_file", rewriting)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    assert exc.value.stage == "hosts"
    assert platform.calls["start_process"] == 0


@pytest.mark.asyncio
async def test_unhealthy_service_fails_start_stage(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    shell.health = ExecResult(exit_code=1, stdout=b"", stderr=b"")
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    err = exc.value
    assert (err.stage, err.category, err.retryable, err.service) == ("start", ErrorCategory.SERVICE, False, "db")


@pytest.mark.asyncio
async def test_start_stage_timeout(platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell) -> None:
    # Extreme setting where an always-timing-out healthcheck is never unhealthy: the start stage deadline backstops.
    _seed_hosts(platform)
    plan = replace(
        _three(),
        units={**_three().units, "db": _unit(healthcheck=Healthcheck(test=("check",), interval_s=2, retries=10_000))},
    )
    shell.health = ExecResult(exit_code=1, stdout=b"", stderr=b"")
    settings = replace(SETTINGS, start_max_s=300.0)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, reaper, plan, settings).start())
    assert exc.value.stage == "start" and exc.value.category is ErrorCategory.TRANSIENT


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", ["x" * 80, "web/app", "-svc", "svc_"])
async def test_bad_unit_label_rejected_before_any_create(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, unit: str
) -> None:
    # Unit names go into the flotilla/unit label and cannot be rewritten (reclamation and reconciliation list by it);
    # invalid ones fail at construction, before any create is sent.
    names = {"main": frozenset({"main"}), unit: frozenset({unit})}
    plan = TrialPlan(
        task="t",
        task_dir=Path("/task"),
        agent_service="main",
        units={"main": _unit(), unit: _unit()},
        networks={"default": Network(internal=False, members=frozenset(names), names=names)},
    )
    reaper.track("t1")
    creates = platform.calls["create"]
    with pytest.raises(ValueError):
        Trial(platform, clock, LAUNCH, reaper, plan, "t1", SETTINGS)
    assert platform.calls["create"] == creates


@pytest.mark.asyncio
async def test_task_slug_and_user_labels_sanitized(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    # A task path with "/" and too long must be sanitized into a value the platform accepts
    # (the fake validates with K8s rules).
    _seed_hosts(platform)
    plan = replace(_three(), task="fixture-suite/cvebench/" + "y" * 100)
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    got = platform.spec_of(ready.handles["main"].iid).labels
    assert labels.is_valid_value(got[labels.TASK], platform.caps.max_label_value_len)
    assert got[labels.TASK].startswith("fixture-suite-cvebench-")


def test_sanitize_keeps_distinct_values_distinct() -> None:
    a = labels.sanitize_value("tasks/" + "a" * 80 + "/1", 63)
    b = labels.sanitize_value("tasks/" + "a" * 80 + "/2", 63)
    assert a != b and len(a) <= 63 and len(b) <= 63
    assert labels.sanitize_value("ok-value", 63) == "ok-value"  # valid values kept as-is
    assert labels.is_valid_value(labels.sanitize_value("///", 63), 63)
