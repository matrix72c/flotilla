"""Unit tests for `Trial`: stage order, link skipped for single service, recreate before wire, hosts, per-stage
deadlines and error attribution."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from pathlib import Path

import pytest
import pytest_asyncio

from flotilla.core import labels
from flotilla.core.anchor import Anchor, AnchorSettings
from flotilla.core.deletion import Deleter
from flotilla.core.reaper import Reaper, ReaperSettings
from flotilla.core.trial import RECREATE_DELAYS_S, Trial, TrialSettings
from flotilla.core.volumes import FRAMEWORK_TMPFS
from flotilla.models.plan import (
    Dependency,
    ExecContext,
    Healthcheck,
    Mount,
    Network,
    TrialPlan,
    TrialVolume,
    Unit,
    Upload,
)
from flotilla.platform.base import (
    ErrorCategory,
    ExecAttempt,
    ExecResult,
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    InstanceSpec,
    InstanceState,
    InstanceStatus,
    ProcessSpec,
    Resources,
    TmpfsMount,
    Topology,
)
from flotilla.platform.sandbox_root import BUSYBOX, busybox_binary
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree

CTX = ExecContext(env={"PATH": "/usr/bin:/bin"}, uid=0, gid=0, cwd="/")
SETTINGS = TrialSettings(external=ExternalPolicy(mode="any"))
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
    """exec handler: anchor commands go to SharedTree; unit commands succeed (healthchecks too)."""

    def __init__(self, platform: FakePlatform, tree: SharedTree, anchor_iid: str) -> None:
        self._tree_exec = platform.exec_handler  # SharedTree already installed
        self._anchor = anchor_iid
        self.unit_calls: list[tuple[str, ProcessSpec]] = []
        platform.set_exec_handler(self._exec)
        self.health = ExecResult(exit_code=0, stdout=b"", stderr=b"")

    def _exec(self, iid: str, proc: ProcessSpec) -> ExecResult:
        if iid == self._anchor:
            return self._tree_exec(iid, proc)
        self.unit_calls.append((iid, proc))
        if proc.argv == ("check",):
            return self.health
        return ExecResult(exit_code=0, stdout=b"", stderr=b"")


@pytest_asyncio.fixture
async def anchor(platform: FakePlatform, clock: ManualClock, tree: SharedTree) -> AsyncIterator[Anchor]:
    a = Anchor(platform, clock, "L1", AnchorSettings(image="anchor@sha256:abc"))
    await clock.run(a.start())
    await a.root.mkdir("launches/L1", stage="prepare")
    yield a
    await a.close()


@pytest.fixture
def reaper(platform: FakePlatform, clock: ManualClock, anchor: Anchor) -> Reaper:
    return Reaper(platform, clock, anchor, Deleter(platform, clock), ReaperSettings())


@pytest.fixture
def shell(platform: FakePlatform, tree: SharedTree, anchor: Anchor) -> Shell:
    assert anchor.iid is not None
    return Shell(platform, tree, anchor.iid)


def _new_trial(
    platform: FakePlatform,
    clock: ManualClock,
    anchor: Anchor,
    reaper: Reaper,
    plan: TrialPlan,
    settings: TrialSettings = SETTINGS,
) -> Trial:
    reaper.track("t1")
    return Trial(platform, clock, anchor, reaper, plan, "t1", settings)


def _seed_hosts(platform: FakePlatform) -> None:
    """The /etc/hosts the platform presets on every new instance."""
    platform.initial_files["/etc/hosts"] = SYSTEM_HOSTS


def _tape_anchor_execs(
    platform: FakePlatform,
    clock: ManualClock,
    anchor: Anchor,
    monkeypatch: pytest.MonkeyPatch,
    *,
    before: Callable[[tuple[str, ...]], Awaitable[None]] | None = None,
) -> list[tuple[float, tuple[str, ...]]]:
    """Record (virtual time, argv) of every command the anchor is issued, in issue order; `before` runs first."""
    issued: list[tuple[float, tuple[str, ...]]] = []
    original = platform.exec

    async def exec_(handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None) -> ExecResult:
        if handle.iid == anchor.iid:
            if before is not None:
                await before(proc.argv)
            issued.append((clock.monotonic(), proc.argv))
        return await original(handle, proc, attempt=attempt)

    monkeypatch.setattr(platform, "exec", exec_)
    return issued


def _volume_steps(issued: list[tuple[float, tuple[str, ...]]], key: str) -> list[tuple[float, str]]:
    """The anchor commands aimed at volume `key`, as (issue time, command)."""
    return [
        (at, next(arg for arg in argv if arg in {"mkdir", "chown", "tar", "rm"}))
        for at, argv in issued
        if f"/t1/{key}" in argv[-1]
    ]


# ───────────────────────────── Happy path ─────────────────────────────


@pytest.mark.asyncio
async def test_three_unit_trial_reaches_ready(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    trial = _new_trial(platform, clock, anchor, reaper, _three())
    ready = await clock.run(trial.start())
    assert set(ready.handles) == {"main", "app", "db"}
    assert set(ready.pids) == {"main", "app", "db"}
    assert set(ready.timings) == {"create", "address", "hosts", "wire", "start"}
    assert not ready.recreated
    # One link, members are all units, topology is the default network.
    assert platform.calls["link"] == 1
    topo = platform.topology_of(ready.handles["db"].iid)
    assert topo == Topology(networks={"default": frozenset({"main", "app", "db"})})
    # A normal trial does not list by label: only the few calls from anchor startup.
    lists_before_release = platform.calls["list"]
    reaper.release("t1")
    await clock.run(reaper.close())
    assert platform.calls["list"] == lists_before_release


@pytest.mark.asyncio
async def test_readonly_root_gets_the_framework_tmpfs_and_busybox_on_every_attempt(
    platform: FakePlatform,
    clock: ManualClock,
    anchor: Anchor,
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
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, plan).start())
    assert ready.recreated == {"main"} and len(attempts) == 2
    assert all(spec.readonly_rootfs and not spec.volumes for spec in attempts)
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
    anchor: Anchor,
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
            raise FlotillaError(
                "effective filesystem mismatch", stage="create", category=ErrorCategory.INVALID, retryable=False
            )
        return state

    monkeypatch.setattr(platform, "get", reject)
    creates = platform.calls["create"]
    trial = _new_trial(platform, clock, anchor, reaper, plan)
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
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    spec = platform.spec_of(ready.handles["app"].iid)
    assert spec.entrypoint == ("tail", "-f", "/dev/null")
    assert spec.labels[labels.TRIAL] == "t1" and spec.labels[labels.UNIT] == "app"
    assert spec.labels[labels.ROLE] == labels.ROLE_UNIT and spec.labels[labels.LAUNCH] == "L1"
    assert spec.volumes == () and spec.tmpfs_mounts == ()
    assert spec.external.mode == "any"
    assert spec.timeout_seconds == min(SETTINGS.ttl_s, platform.caps.max_ttl_seconds or SETTINGS.ttl_s)


@pytest.mark.asyncio
async def test_hosts_block_written_and_system_entries_kept(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    content = (platform.file(ready.handles["main"].iid, "/etc/hosts") or b"").decode()
    assert content.startswith(SYSTEM_HOSTS.decode())
    for unit in ("main", "app", "db"):
        assert f"{ready.addresses[unit]}\t{unit}\n" in content


@pytest.mark.asyncio
async def test_declared_extra_hosts_reach_the_sandbox_hosts_file(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    base = _three()
    main = replace(base.units["main"], extra_hosts={"license": "10.9.9.9"})
    plan = replace(base, units={**base.units, "main": main})
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, plan).start())
    content = (platform.file(ready.handles["main"].iid, "/etc/hosts") or b"").decode()
    assert "10.9.9.9\tlicense\n" in content
    peers = (platform.file(ready.handles["db"].iid, "/etc/hosts") or b"").decode()
    assert "license" not in peers  # declared by main, written only for main


@pytest.mark.asyncio
async def test_business_starts_only_after_wire_and_hosts(
    platform: FakePlatform,
    clock: ManualClock,
    anchor: Anchor,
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
    await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    first_start = order.index("start_process")
    assert order.index("link") < first_start
    # BusyBox and the hosts file per unit.
    assert order.count("write_file") == 6 and all(i < first_start for i, op in enumerate(order) if op == "write_file")


@pytest.mark.asyncio
async def test_busybox_is_written_into_each_unit_before_its_first_command(
    platform: FakePlatform,
    clock: ManualClock,
    anchor: Anchor,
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
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    for handle in ready.handles.values():
        mine = [r for r in requests if r[1] == handle.iid]
        assert mine[:2] == [
            ("make_dir", handle.iid, "/.flotilla/bin", 0o755, 0, 0),
            ("write_file", handle.iid, BUSYBOX, 0o755, 0, 0),
        ]
        assert platform.file(handle.iid, BUSYBOX) == busybox_binary()


@pytest.mark.asyncio
async def test_single_unit_trial_skips_link(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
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
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, plan).start())
    assert platform.calls["link"] == 0
    assert "wire" not in ready.timings
    # No peer to look up: the address round-trip and the hosts write are skipped, so a backend
    # without an internal address per sandbox runs single-service trials.
    assert "address" not in ready.timings and "hosts" not in ready.timings
    assert not ready.addresses and platform.calls["internal_address"] == resolved
    assert platform.spec_of(ready.handles["main"].iid).group is None  # no networking, no group


@pytest.mark.asyncio
async def test_single_unit_with_extra_hosts_still_writes_declared_entries(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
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
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, plan).start())
    assert "hosts" in ready.timings and "address" not in ready.timings
    assert platform.calls["internal_address"] == resolved
    content = (platform.file(ready.handles["main"].iid, "/etc/hosts") or b"").decode()
    assert "10.9.9.9\tlicense\n" in content
    assert "\tmain\n" not in content  # own name unresolved: left to platform DNS, not written


@pytest.mark.asyncio
async def test_linked_units_share_one_group_per_trial(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    groups = {platform.spec_of(h.iid).group for h in ready.handles.values()}
    assert len(groups) == 1 and None not in groups
    reaper.track("t2")
    other = await clock.run(Trial(platform, clock, anchor, reaper, _three(), "t2", SETTINGS).start())
    assert platform.spec_of(other.handles["main"].iid).group not in groups  # one group per trial


# ───────────────────────────── prepare ─────────────────────────────


@pytest.mark.asyncio
async def test_prepare_creates_trial_dirs_before_units(
    platform: FakePlatform,
    clock: ManualClock,
    anchor: Anchor,
    reaper: Reaper,
    tree: SharedTree,
    shell: Shell,
    tmp_path: Path,
) -> None:
    _seed_hosts(platform)
    source = tmp_path / "binds" / "0"
    (source / "conf.d").mkdir(parents=True)
    (source / "conf.d" / "app.conf").write_text("listen 80\n")
    plan = replace(
        _three(),
        task_dir=tmp_path,
        volumes=(
            TrialVolume("static", owner=(1234, 2345)),
            TrialVolume("data", owner=(999, 999)),
            TrialVolume("binds/0", copy_from="binds/0"),
        ),
        units={
            **_three().units,
            "app": _unit(mounts=(Mount("static", "/srv", False), Mount("binds/0", "/etc/x", False))),
            "db": _unit(
                healthcheck=Healthcheck(test=("check",), interval_s=2),
                mounts=(Mount("data", "/var/lib", False),),
            ),
        },
    )
    creates_before = platform.calls["create"]
    tree.events.clear()
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, plan).start())
    assert {"launches/L1/t1/static", "launches/L1/t1/data", "launches/L1/t1/binds/0"} <= tree.dirs
    assert "launches/L1/t1/binds/0/conf.d" in tree.dirs  # subdirectory extracted, not as binds/0/0
    assert tree.content("launches/L1/t1/binds/0/conf.d/app.conf") == b"listen 80\n"
    assert "launches/L1/t1/binds/0/_source.tar" not in tree.files  # staging removed after extraction
    assert tree.owners["launches/L1/t1/static"] == "1234:2345"  # an empty named volume, chowned to its declared owner
    assert tree.owners["launches/L1/t1/data"] == "999:999"
    assert platform.calls["create"] - creates_before == 3
    app_keys = [v.key for v in platform.spec_of(ready.handles["app"].iid).volumes]
    assert "launches/L1/t1/static" in app_keys and "launches/L1/t1/binds/0" in app_keys
    # After release the directory is deleted once all instances are gone.
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not any(d.startswith("launches/L1/t1") for d in tree.dirs)


@pytest.mark.asyncio
async def test_prepare_failure_creates_no_units(
    platform: FakePlatform,
    clock: ManualClock,
    anchor: Anchor,
    reaper: Reaper,
    tree: SharedTree,
    shell: Shell,
    tmp_path: Path,
) -> None:
    (tmp_path / "binds" / "0").mkdir(parents=True)
    plan = replace(_three(), task_dir=tmp_path, volumes=(TrialVolume("binds/0", copy_from="binds/0"),))
    creates = platform.calls["create"]
    platform.inject_fault(
        "write_file",
        FlotillaError("503", stage="run", category=ErrorCategory.TRANSIENT, retryable=True),
    )
    try:
        with pytest.raises(FlotillaError) as exc:
            await clock.run(_new_trial(platform, clock, anchor, reaper, plan).start())
    finally:
        platform.clear_faults()
    assert exc.value.stage == "prepare"
    assert platform.calls["create"] == creates
    # A half-built trial directory is registered and deleted on release.
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not any(d.startswith("launches/L1/t1") for d in tree.dirs)


@pytest.mark.asyncio
async def test_prepare_prepares_volumes_concurrently(
    platform: FakePlatform,
    clock: ManualClock,
    anchor: Anchor,
    reaper: Reaper,
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Volumes no longer queue behind one another; each volume's own mkdir still precedes its chown."""
    _seed_hosts(platform)
    plan = replace(
        _three(),
        volumes=(
            TrialVolume("static", owner=(1234, 2345)),
            TrialVolume("data", owner=(999, 999)),
            TrialVolume("shared"),
        ),
    )
    # Every anchor command costs 5s: one after another 1 + 2 + 2 + 1 commands, side by side 1 + 2.
    platform.set_latency("exec", 5.0)
    issued = _tape_anchor_execs(platform, clock, anchor, monkeypatch)
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, plan).start())
    assert ready.timings["prepare"] == pytest.approx(15.0)
    began = issued[0][0]  # the base directory, which every volume is created under
    static, data, shared = (_volume_steps(issued, key) for key in ("static", "data", "shared"))
    assert static == [(began + 5.0, "mkdir"), (began + 10.0, "chown")]
    assert data == [(began + 5.0, "mkdir"), (began + 10.0, "chown")]
    assert shared == [(began + 5.0, "mkdir")]
    assert max(static[0][0], data[0][0], shared[0][0]) < min(static[1][0], data[1][0])
    reaper.release("t1")
    await clock.run(reaper.close())


@pytest.mark.asyncio
async def test_prepare_failure_cancels_sibling_volumes_and_still_removes_staging(
    platform: FakePlatform,
    clock: ManualClock,
    anchor: Anchor,
    reaper: Reaper,
    shell: Shell,
    tree: SharedTree,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing volume takes the others down; a seed cancelled while extracting still removes its archive."""
    _seed_hosts(platform)
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "f").write_text("x")
    plan = replace(
        _three(), task_dir=tmp_path, volumes=(TrialVolume("a", copy_from="a"), TrialVolume("b", owner=(1, 1)))
    )
    platform.set_latency("exec", 5.0)
    extracting = asyncio.Event()

    async def fail_b_once_a_extracts(argv: tuple[str, ...]) -> None:
        if "tar" in argv:
            extracting.set()
        elif argv[0] == "chown" and argv[-1].endswith("/b"):
            await extracting.wait()
            raise FlotillaError("503", stage="run", category=ErrorCategory.TRANSIENT, retryable=True)

    issued = _tape_anchor_execs(platform, clock, anchor, monkeypatch, before=fail_b_once_a_extracts)
    creates = platform.calls["create"]
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, anchor, reaper, plan).start())
    assert exc.value.stage == "prepare"
    assert platform.calls["create"] == creates
    steps = _volume_steps(issued, "a")
    assert [step for _, step in steps] == ["mkdir", "tar", "rm"]
    assert steps[2][0] - steps[1][0] == pytest.approx(0.0)  # the 5s extraction was cut short, not run to its end
    assert "launches/L1/t1/a/_source.tar" not in tree.files  # the archive is gone although its extraction was cut short
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not any(d.startswith("launches/L1/t1") for d in tree.dirs)


# ───────────────────────────── upload ─────────────────────────────


@pytest.mark.asyncio
async def test_uploads_run_unit_by_unit_concurrently_in_plan_order(
    platform: FakePlatform,
    clock: ManualClock,
    anchor: Anchor,
    reaper: Reaper,
    shell: Shell,
    tmp_path: Path,
) -> None:
    """Units upload at the same time; within a unit the plan's order still holds."""
    _seed_hosts(platform)
    (tmp_path / "conf.d").mkdir()
    (tmp_path / "conf.d" / "app.conf").write_text("listen 80\n")
    (tmp_path / "entry.sh").write_text("#!/bin/sh\nexec /bin/app\n")
    uploads = (Upload(Path("conf.d"), "/etc/app"), Upload(Path("entry.sh"), "/entry.sh"))
    plan = replace(
        _three(),
        task_dir=tmp_path,
        units={**_three().units, "main": _unit(uploads=uploads), "app": _unit(uploads=uploads)},
    )
    # Every archive write costs 10s: four uploads over two units take two rounds, not four.
    platform.set_latency("write_file", 10.0)
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, plan).start())
    assert ready.timings["upload"] == pytest.approx(20.0)
    for unit in ("main", "app"):
        iid = ready.handles[unit].iid
        roots = [
            proc.argv[5] for called, proc in shell.unit_calls if called == iid and proc.argv[1:3] == ("tar", "-xf")
        ]
        assert roots == ["/etc/app", "/"]  # the directory into /etc/app, then the file whose root is /
    db = ready.handles["db"].iid
    assert not any(called == db and proc.argv[1:3] == ("tar", "-xf") for called, proc in shell.unit_calls)
    reaper.release("t1")
    await clock.run(reaper.close())


# ───────────────────────────── create and recreate ─────────────────────────────


@pytest.mark.asyncio
async def test_unit_terminal_before_running_is_recreated_after_a_wait(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    created: list[tuple[str, float]] = []

    def fail_first_db(iid: str, spec: InstanceSpec) -> None:
        if spec.labels.get(labels.UNIT) == "db":
            created.append((iid, clock.monotonic()))
            if len(created) == 1:
                platform.set_status(iid, InstanceStatus.TERMINAL, reason="Failed")

    platform.on_create = fail_first_db
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    assert ready.recreated == {"db"}
    assert ready.handles["db"].iid == created[1][0] != created[0][0]
    # Platform trouble comes in windows: the replacement does not land in the one that took the first instance.
    assert created[1][1] - created[0][1] >= RECREATE_DELAYS_S[0]
    assert platform.spec_of(ready.handles["db"].iid).group == platform.spec_of(ready.handles["main"].iid).group
    await clock.advance(5.0)
    assert created[0][0] not in {s.iid for s in platform.instances()}  # old instance deleted


@pytest.mark.asyncio
async def test_unit_terminal_every_time_gives_up_after_the_last_wait(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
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
        await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    assert exc.value.stage == "create" and exc.value.retryable
    assert len(created) == len(RECREATE_DELAYS_S) + 1
    assert clock.monotonic() - began >= sum(RECREATE_DELAYS_S)
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not [s for s in platform.instances() if s.labels.get(labels.ROLE) == labels.ROLE_UNIT]


@pytest.mark.asyncio
async def test_unit_stuck_pending_is_replaced_after_the_pending_limit(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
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
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, _three(), settings).start())
    assert ready.recreated == {"db"} and ready.handles["db"].iid != stuck[0]
    assert 60.0 <= ready.timings["create"] < settings.create_timeout_s
    assert clock.monotonic() - began < settings.create_timeout_s


@pytest.mark.asyncio
async def test_every_replacement_pending_gives_up_after_the_last_wait(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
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
        await clock.run(_new_trial(platform, clock, anchor, reaper, _three(), settings).start())
    assert exc.value.stage == "create" and exc.value.retryable
    assert len(created) == len(RECREATE_DELAYS_S) + 1
    assert clock.monotonic() - began < settings.create_timeout_s
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not [s for s in platform.instances() if s.labels.get(labels.ROLE) == labels.ROLE_UNIT]


@pytest.mark.asyncio
async def test_non_retryable_create_error_is_not_recreated(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    platform.inject_fault(
        "create", FlotillaError("no image", stage="run", category=ErrorCategory.IMAGE, retryable=False)
    )
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    assert (exc.value.stage, exc.value.category) == ("create", ErrorCategory.IMAGE)


@pytest.mark.asyncio
async def test_create_timeout_reports_create_stage(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    platform.create_status = InstanceStatus.PENDING  # never RUNNING
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    assert exc.value.stage == "create" and exc.value.retryable
    # After failure, created instances are all owned by the reaper.
    reaper.release("t1")
    await clock.run(reaper.close())
    assert not [s for s in platform.instances() if s.labels.get(labels.ROLE) == labels.ROLE_UNIT]


# ───────────────────────────── Error attribution for wire / hosts / start ─────────────────────────────


@pytest.mark.asyncio
async def test_link_rejection_is_wire_invalid(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    platform.inject_fault("link", FlotillaError("413", stage="run", category=ErrorCategory.INVALID, retryable=False))
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    assert (exc.value.stage, exc.value.category) == ("wire", ErrorCategory.INVALID)
    assert platform.calls["start_process"] == 0


@pytest.mark.asyncio
async def test_link_timeout_is_wire_transient(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    platform.set_latency("link", 1000.0)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    assert (exc.value.stage, exc.value.category, exc.value.retryable) == ("wire", ErrorCategory.TRANSIENT, True)


@pytest.mark.asyncio
async def test_hosts_readback_mismatch_fails(
    platform: FakePlatform,
    clock: ManualClock,
    anchor: Anchor,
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
        await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    assert exc.value.stage == "hosts"
    assert platform.calls["start_process"] == 0


@pytest.mark.asyncio
async def test_unhealthy_service_fails_start_stage(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    _seed_hosts(platform)
    shell.health = ExecResult(exit_code=1, stdout=b"", stderr=b"")
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    err = exc.value
    assert (err.stage, err.category, err.retryable, err.service) == ("start", ErrorCategory.SERVICE, False, "db")


@pytest.mark.asyncio
async def test_start_stage_timeout(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    # Extreme setting where an always-timing-out healthcheck is never unhealthy: the start stage deadline backstops.
    _seed_hosts(platform)
    plan = replace(
        _three(),
        units={**_three().units, "db": _unit(healthcheck=Healthcheck(test=("check",), interval_s=2, retries=10_000))},
    )
    shell.health = ExecResult(exit_code=1, stdout=b"", stderr=b"")
    settings = replace(SETTINGS, start_max_s=300.0)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, anchor, reaper, plan, settings).start())
    assert exc.value.stage == "start" and exc.value.category is ErrorCategory.TRANSIENT


@pytest.mark.asyncio
async def test_launch_deactivated_reports_lost(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    for _ in range(1000):
        platform.inject_fault(
            "renew", FlotillaError("503", stage="run", category=ErrorCategory.TRANSIENT, retryable=True)
        )
    await clock.advance(AnchorSettings(image="x").lost_after_s)
    platform.clear_faults()
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, anchor, reaper, _three()).start())
    assert exc.value.category is ErrorCategory.LOST and exc.value.stage == "create"


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", ["x" * 80, "web/app", "-svc", "svc_"])
async def test_bad_unit_label_rejected_before_any_create(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, unit: str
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
        Trial(platform, clock, anchor, reaper, plan, "t1", SETTINGS)
    assert platform.calls["create"] == creates


@pytest.mark.asyncio
async def test_task_slug_and_user_labels_sanitized(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, shell: Shell
) -> None:
    # A task path with "/" and too long must be sanitized into a value the platform accepts
    # (the fake validates with K8s rules).
    _seed_hosts(platform)
    plan = replace(_three(), task="fixture-suite/cvebench/" + "y" * 100)
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, plan).start())
    got = platform.spec_of(ready.handles["main"].iid).labels
    assert labels.is_valid_value(got[labels.TASK], platform.caps.max_label_value_len)
    assert got[labels.TASK].startswith("fixture-suite-cvebench-")


def test_sanitize_keeps_distinct_values_distinct() -> None:
    a = labels.sanitize_value("tasks/" + "a" * 80 + "/1", 63)
    b = labels.sanitize_value("tasks/" + "a" * 80 + "/2", 63)
    assert a != b and len(a) <= 63 and len(b) <= 63
    assert labels.sanitize_value("ok-value", 63) == "ok-value"  # valid values kept as-is
    assert labels.is_valid_value(labels.sanitize_value("///", 63), 63)


@pytest.mark.asyncio
async def test_prepare_opens_writable_mounts_of_privileged_runtime_units(
    platform: FakePlatform, clock: ManualClock, anchor: Anchor, reaper: Reaper, tree: SharedTree, shell: Shell
) -> None:
    _seed_hosts(platform)
    platform.caps = replace(platform.caps, privileged_runtime=True, devices=frozenset({"kvm"}))
    plan = replace(
        _three(),
        volumes=(TrialVolume("cache", owner=(999, 999)), TrialVolume("shared"), TrialVolume("ro")),
        units={
            **_three().units,
            "main": _unit(
                devices=frozenset({"kvm"}),
                mounts=(Mount("cache", "/cache", False), Mount("ro", "/ro", True)),
            ),
            "app": _unit(mounts=(Mount("shared", "/shared", False),)),
        },
    )
    tree.events.clear()
    ready = await clock.run(_new_trial(platform, clock, anchor, reaper, plan).start())
    assert [e for e in tree.events if e.startswith("open ")] == ["open launches/L1/t1/cache"]
    assert tree.modes["launches/L1/t1/cache"] == "0777" and tree.owners["launches/L1/t1/cache"] == "999:999"
    assert "launches/L1/t1/shared" not in tree.modes and "launches/L1/t1/ro" not in tree.modes
    spec = platform.spec_of(ready.handles["main"].iid)
    assert spec.privileged and spec.devices == {"kvm"}
    reaper.release("t1")
    await clock.run(reaper.close())
