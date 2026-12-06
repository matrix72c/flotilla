"""Unit tests for `Trial`: stage order, connect before start, recreate before connect, per-stage deadlines and error
attribution."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from flotilla.core import labels
from flotilla.core.deletion import Deleter
from flotilla.core.reaper import Reaper, ReaperSettings
from flotilla.core.trial import RECREATE_DELAYS_S, Trial, TrialSettings
from flotilla.core.volumes import FRAMEWORK_DIR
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
)
from flotilla.platform.toolkit import BUSYBOX
from flotilla.storage.sandbox import SandboxSettings, SandboxStorage
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree

CTX = ExecContext(env={"PATH": "/usr/bin:/bin"}, uid=0, gid=0, cwd="/")
SETTINGS = TrialSettings(external=ExternalPolicy(mode="any"))
STORAGE = SandboxSettings(image="storage@sha256:abc")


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
    return Trial(platform, clock, LAUNCH, reaper, plan, "t1", settings, storage=_storage(platform, clock))


def _storage(platform: FakePlatform, clock: ManualClock) -> SandboxStorage:
    return SandboxStorage(
        "work", platform, clock, STORAGE, labels={labels.LAUNCH: LAUNCH, labels.ROLE: labels.ROLE_STORAGE}
    )


# ───────────────────────────── Happy path ─────────────────────────────


@pytest.mark.asyncio
async def test_three_unit_trial_reaches_ready(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    trial = _new_trial(platform, clock, reaper, _three())
    ready = await clock.run(trial.start())
    assert set(ready.handles) == {"main", "app", "db"}
    assert all(platform.main_pid(handle.iid) for handle in ready.handles.values())
    assert set(ready.timings) == {"create", "connect", "start"}
    assert not ready.recreated
    # One connect, members are all units, topology is the default network.
    assert platform.calls["connect"] == 1
    topo = platform.topology_of(ready.handles["db"].iid)
    assert topo is not None
    assert {name: net.members for name, net in topo.networks.items()} == {"default": frozenset({"main", "app", "db"})}
    # A normal trial does not list by label: only a create of unknown outcome does.
    lists_before_release = platform.calls["list"]
    reaper.release("t1")
    await clock.run(reaper.close())
    assert platform.calls["list"] == lists_before_release


@pytest.mark.asyncio
async def test_readonly_root_gets_the_framework_tmpfs_on_every_attempt(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    shell: Shell,
    tree: SharedTree,
) -> None:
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
    framework = attempts[0].tmpfs_mounts[-1]
    assert all(spec.tmpfs_mounts == (*main.tmpfs_mounts, framework) for spec in attempts)
    assert framework.mount_path == FRAMEWORK_DIR and framework.mode == 0o1777
    # Room for the largest transfer the deployment states, plus headroom.
    assert framework.size_bytes == (platform.caps.max_transfer_bytes or 512 * 1024 * 1024) + 32 * 1024 * 1024
    handle = ready.handles["main"]
    with pytest.raises(FlotillaError, match="read-only"):
        await platform.write_file(handle, "/root-write", b"no", mode=0o600, uid=0, gid=0)
    await platform.write_file(handle, "/tmp/works", b"yes", mode=0o600, uid=1000, gid=1001)
    assert await platform.read_file(handle, "/tmp/works") == b"yes"
    await platform.write_file(handle, "/.flotilla/scratch.tar", b"yes", mode=0o600, uid=1000, gid=1001)
    main_pid = platform.main_pid(handle.iid)
    assert main_pid is not None
    process = platform.process_spec(handle.iid, main_pid)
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
    ready = await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    spec = platform.spec_of(ready.handles["app"].iid)
    assert spec.entrypoint == ()  # the backend's own placeholder, if it needs one
    assert spec.main is not None and spec.main.argv == _three().units["app"].command
    assert spec.labels[labels.TRIAL] == "t1" and spec.labels[labels.UNIT] == "app"
    assert spec.labels[labels.ROLE] == labels.ROLE_UNIT and spec.labels[labels.LAUNCH] == "L1"
    assert spec.mounts == () and spec.tmpfs_mounts == ()
    assert spec.external.mode == "any"
    assert spec.timeout_seconds == min(SETTINGS.ttl_s, platform.caps.max_ttl_seconds or SETTINGS.ttl_s)


@pytest.mark.asyncio
async def test_business_starts_only_after_connect(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # PRD N1: main processes start only after the topology is in effect.
    order: list[str] = []
    for name in ("connect", "start"):
        original = getattr(platform, name)

        async def wrapped(*a: object, _orig: object = original, _name: str = name, **kw: object) -> object:
            order.append(_name)
            return await _orig(*a, **kw)  # type: ignore[operator]

        monkeypatch.setattr(platform, name, wrapped)
    await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    assert order.index("connect") < order.index("start")


@pytest.mark.asyncio
async def test_single_unit_trial_has_no_link(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    plan = TrialPlan(
        task="solo",
        task_dir=Path("/task"),
        units={"main": _unit()},
        networks={"default": Network(internal=False, members=frozenset({"main"}), names={"main": frozenset({"main"})})},
        external_units=frozenset({"main"}),
    )
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    # The backend is still told the topology (it owns `extra_hosts` and names); there is no peer to link.
    [(members, topology)] = platform.connect_calls
    assert set(members) == {"main"} and not topology.linked()
    assert platform.spec_of(ready.handles["main"].iid).group is None  # no peer, no group


@pytest.mark.asyncio
async def test_linked_units_share_one_group_per_trial(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    ready = await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    groups = {platform.spec_of(h.iid).group for h in ready.handles.values()}
    assert len(groups) == 1 and None not in groups
    reaper.track("t2")
    other = await clock.run(
        Trial(platform, clock, LAUNCH, reaper, _three(), "t2", SETTINGS, storage=_storage(platform, clock)).start()
    )
    assert platform.spec_of(other.handles["main"].iid).group not in groups  # one group per trial


# ───────────────────────────── prepare ─────────────────────────────

BASE = "launches/L1/t1"


def _as(uid: int, gid: int) -> ExecContext:
    return replace(CTX, uid=uid, gid=gid)


def _with_shared_volume(**units: Unit) -> TrialPlan:
    """`_three()` with trial volume `shared`; the given units replace theirs."""
    return replace(_three(), volumes=(TrialVolume("shared"),), units={**_three().units, **units})


def _storage_specs(platform: FakePlatform, monkeypatch: pytest.MonkeyPatch) -> list[InstanceSpec]:
    """Every storage sandbox created from here on, by its spec."""
    created: list[InstanceSpec] = []
    original = platform.create

    async def create(spec: InstanceSpec) -> InstanceHandle:
        if spec.labels.get(labels.ROLE) == labels.ROLE_STORAGE:
            created.append(spec)
        return await original(spec)

    monkeypatch.setattr(platform, "create", create)
    return created


@pytest.mark.asyncio
async def test_seeding_writes_content_before_any_unit_exists_as_its_one_writer(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    tree: SharedTree,
    shell: Shell,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A volume with content is written into the work storage by a storage sandbox before the units are created,
    owned by the volume's one writer and with the source's permission bits; the sandbox goes once it is done."""
    conf = tmp_path / "binds" / "0" / "conf.d"
    conf.mkdir(parents=True)
    conf.chmod(0o750)
    (conf / "app.conf").write_text("listen 80\n")
    (conf / "app.conf").chmod(0o640)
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
    created = _storage_specs(platform, monkeypatch)
    units_at_seeding: list[int] = []
    put = tree.make_dir

    def make_dir(key: str, mode: int, uid: int, gid: int) -> None:
        units_at_seeding.append(sum(1 for i in platform.instances() if i.labels.get(labels.ROLE) == labels.ROLE_UNIT))
        put(key, mode, uid, gid)

    monkeypatch.setattr(tree, "make_dir", make_dir)
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert list(ready.timings)[:2] == ["prepare", "create"]
    [spec] = created
    assert (spec.image, spec.entrypoint, spec.privileged) == ("storage@sha256:abc", ("/bin/sleep", "2147483647"), False)
    assert spec.labels == {labels.LAUNCH: LAUNCH, labels.ROLE: labels.ROLE_STORAGE}
    assert spec.mounts == (SharedVolume(key="", mount_path="/flotilla-root", read_only=False),)
    assert spec.external.mode == "none" and spec.timeout_seconds == 600
    assert units_at_seeding[0] == 0
    key = f"{BASE}/binds/0/conf.d/app.conf"
    assert (tree.content(key), tree.owners[key], tree.modes[key]) == (b"listen 80\n", "1234:2345", "0640")
    assert tree.modes[f"{BASE}/binds/0/conf.d"] == "0750"
    assert f"{BASE}/unused" not in tree.dirs  # nothing mounts or seeds it
    assert platform.file(ready.handles["app"].iid, "/etc/x/conf.d/app.conf") == b"listen 80\n"  # via its mount
    assert not any(i.labels.get(labels.ROLE) == labels.ROLE_STORAGE for i in platform.instances())
    reaper.release("t1")
    await clock.run(reaper.close())


@pytest.mark.asyncio
async def test_mounts_carry_every_identity_that_writes_the_volume(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Making a volume writable is the backend's: the core states who writes it, and seeds nothing that is empty."""
    plan = _with_shared_volume(
        main=_unit(context=_as(1000, 1000), mounts=(SharedVolume("shared", "/shared", False),)),
        app=_unit(context=_as(2000, 2000), mounts=(SharedVolume("shared", "/shared", False),)),
        db=_unit(
            healthcheck=Healthcheck(test=("check",), interval_s=2),
            context=_as(3000, 3000),
            mounts=(SharedVolume("shared", "/shared", True),),
        ),
    )
    created = _storage_specs(platform, monkeypatch)
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    mounts = {unit: platform.spec_of(handle.iid).mounts for unit, handle in ready.handles.items()}
    assert {unit: [m.writers for m in ms] for unit, ms in mounts.items()} == {
        "main": [frozenset({(1000, 1000), (2000, 2000)})],
        "app": [frozenset({(1000, 1000), (2000, 2000)})],
        "db": [frozenset()],  # read-only
    }
    assert "prepare" not in ready.timings and not created
    reaper.release("t1")
    await clock.run(reaper.close())


@pytest.mark.asyncio
async def test_content_of_a_volume_with_several_writers_or_none_is_written_as_root(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, tree: SharedTree, shell: Shell, tmp_path: Path
) -> None:
    (tmp_path / "seed").mkdir()
    (tmp_path / "seed" / "f").write_text("x")
    plan = replace(
        _with_shared_volume(app=_unit(mounts=(SharedVolume("seed", "/seed", True),))),
        task_dir=tmp_path,
        volumes=(TrialVolume("seed", copy_from="seed"),),
    )
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert (tree.content(f"{BASE}/seed/f"), tree.owners[f"{BASE}/seed/f"]) == (b"x", "0:0")
    assert platform.file(ready.handles["app"].iid, "/seed/f") == b"x"
    reaper.release("t1")
    await clock.run(reaper.close())


@pytest.mark.asyncio
async def test_storage_failure_is_a_prepare_infrastructure_error_before_any_unit(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    shell: Shell,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The storage's own failure is neither the task's nor final: retryable, at prepare, and no unit was created."""
    (tmp_path / "seed").mkdir()
    plan = replace(
        _with_shared_volume(app=_unit(mounts=(SharedVolume("seed", "/seed", True),))),
        task_dir=tmp_path,
        volumes=(TrialVolume("seed", copy_from="seed"),),
    )
    make_dir = platform.make_dir

    async def refusing_dir(handle: InstanceHandle, path: str, *, mode: int, uid: int, gid: int) -> None:
        if path.startswith("/flotilla-root/"):  # the storage sandbox's mount point
            raise FlotillaError("503", category=ErrorCategory.TRANSIENT, retryable=True)
        await make_dir(handle, path, mode=mode, uid=uid, gid=gid)

    monkeypatch.setattr(platform, "make_dir", refusing_dir)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert (exc.value.stage, exc.value.category, exc.value.retryable) == ("prepare", ErrorCategory.TRANSIENT, True)
    assert not platform.iids()  # the storage sandbox went with its operation; no unit was created
    reaper.release("t1")
    await clock.run(reaper.close())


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
async def test_volumes_are_seeded_concurrently(
    platform: FakePlatform,
    clock: ManualClock,
    reaper: Reaper,
    shell: Shell,
    tmp_path: Path,
) -> None:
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
    platform.set_latency("write_file", 5.0)
    ready = await clock.run(_new_trial(platform, clock, reaper, plan).start())
    assert ready.timings["prepare"] == pytest.approx(5.0)  # one file each, at the same time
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
        if path != BUSYBOX:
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


# ───────────────────────────── Error attribution for connect / start ─────────────────────────────


@pytest.mark.asyncio
async def test_connect_rejection_is_connect_invalid(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    platform.inject_fault("connect", FlotillaError("413", category=ErrorCategory.INVALID, retryable=False))
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    assert (exc.value.stage, exc.value.category) == ("connect", ErrorCategory.INVALID)
    assert platform.calls["spawn"] == 0


@pytest.mark.asyncio
async def test_connect_outcome_unknown_keeps_its_class(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    # The platform raises without a stage; the trial sets it on the error itself, so the class and the attributes
    # a caller distinguishes survive.
    lost = ExecOutcomeUnknown("connect outcome unknown", stdout=b"partial", command_id="c-9")
    platform.inject_fault("connect", lost)
    with pytest.raises(ExecOutcomeUnknown) as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    assert exc.value is lost
    assert (lost.stage, lost.stdout, lost.command_id) == ("connect", b"partial", "c-9")
    assert platform.calls["spawn"] == 0


@pytest.mark.asyncio
async def test_connect_timeout_is_transient(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    platform.set_latency("connect", 1000.0)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    assert (exc.value.stage, exc.value.category, exc.value.retryable) == ("connect", ErrorCategory.TRANSIENT, True)


@pytest.mark.asyncio
async def test_unhealthy_service_fails_start_stage(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    shell.health = ExecResult(exit_code=1, stdout=b"", stderr=b"")
    with pytest.raises(FlotillaError) as exc:
        await clock.run(_new_trial(platform, clock, reaper, _three()).start())
    err = exc.value
    assert (err.stage, err.category, err.retryable, err.service) == ("start", ErrorCategory.SERVICE, False, "db")


@pytest.mark.asyncio
async def test_start_stage_timeout(platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell) -> None:
    # Extreme setting where an always-timing-out healthcheck is never unhealthy: the start stage deadline backstops.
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
        Trial(platform, clock, LAUNCH, reaper, plan, "t1", SETTINGS, storage=_storage(platform, clock))
    assert platform.calls["create"] == creates


@pytest.mark.asyncio
async def test_task_slug_and_user_labels_sanitized(
    platform: FakePlatform, clock: ManualClock, reaper: Reaper, shell: Shell
) -> None:
    # A task path with "/" and too long must be sanitized into a value the platform accepts
    # (the fake validates with K8s rules).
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
