"""Unit tests for gc."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from flotilla.core import labels
from flotilla.core.deletion import Deleter
from flotilla.core.gc import Gc
from flotilla.core.volumes import LAUNCHES
from flotilla.platform.base import (
    ErrorCategory,
    ExternalPolicy,
    FlotillaError,
    InstanceSpec,
    Resources,
)
from flotilla.platform.fileroot import FileRoot, LocalRoot
from flotilla.storage.sandbox import SandboxSettings, SandboxStorage
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree

STORAGE = SandboxSettings(image="storage@sha256:abc")
W = 180.0
VIS = 30.0  # the fixture platform's list visibility


def _instance(launch: str, role: str) -> InstanceSpec:
    extra = {labels.UNIT: "web"} if role == labels.ROLE_UNIT else {}
    return InstanceSpec(
        image="svc@sha256:abc",
        entrypoint=("sleep",),
        labels={labels.LAUNCH: launch, labels.TRIAL: "t1", labels.ROLE: role, **extra},
        timeout_seconds=3600,
        resources=Resources(cpu="1", memory="2Gi"),
        mounts=(),
        external=ExternalPolicy(mode="none"),
    )


def _unit(launch: str) -> InstanceSpec:
    return _instance(launch, labels.ROLE_UNIT)


def _leftover(launch: str) -> InstanceSpec:
    """A residual instance found only by the launch-label sweep, with no role label."""
    return dataclasses.replace(_unit(launch), labels={labels.LAUNCH: launch})


def _err() -> FlotillaError:
    return FlotillaError("503", category=ErrorCategory.TRANSIENT, retryable=True)


@pytest.fixture
def root(platform: FakePlatform, clock: ManualClock, tree: SharedTree) -> FileRoot:
    """The work storage's files, each operation in a storage sandbox, as `flotilla gc` reaches them. Runs create
    `launches/`; gc lists it."""
    tree.dirs.add(LAUNCHES)
    return SandboxStorage("work", platform, clock, STORAGE, labels={labels.ROLE: labels.ROLE_STORAGE}).files


@pytest.fixture
def gc(platform: FakePlatform, clock: ManualClock, root: FileRoot) -> Gc:
    return Gc(platform, clock, root, Deleter(platform, clock), window_s=W)


async def _dead(tree: SharedTree, launch: str) -> None:
    """A dead launch: its instances are all gone, its directory is left behind."""
    tree.dirs.update({LAUNCHES, f"launches/{launch}", f"launches/{launch}/t1"})


def _of(platform: FakePlatform, launch: str) -> list[str]:
    """Every live instance carrying the launch label, listed or not yet."""
    return [s.iid for s in platform.instances() if s.labels.get(labels.LAUNCH) == launch]


@pytest.mark.asyncio
async def test_directory_collected_only_after_two_observations(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree, gc: Gc
) -> None:
    await _dead(tree, "L0")
    first = await clock.run(gc.run_once())
    assert first.candidates == {"L0"} and not first.removed  # first pass only records it
    await clock.advance(W - 1)
    assert not (await clock.run(gc.run_once())).removed  # W not yet elapsed
    await clock.advance(1)
    assert (await clock.run(gc.run_once())).removed == {"L0"}
    assert "launches/L0" not in tree.dirs
    assert not platform.instances()  # each storage sandbox went with its operation


@pytest.mark.asyncio
async def test_launch_with_units_is_alive_and_never_collected(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree, gc: Gc
) -> None:
    # Another live process's launch: its units are listed. Repeated rounds never touch it.
    tree.dirs.update({LAUNCHES, "launches/L2", "launches/L2/t1"})
    mine = (await platform.create(_unit("L2"))).iid
    await clock.advance(VIS)
    for _ in range(3):
        report = await clock.run(gc.run_once())
        assert report.alive == {"L2"} and not report.candidates and not report.removed
        await clock.advance(W)
    assert _of(platform, "L2") == [mine] and "launches/L2" in tree.dirs


@pytest.mark.asyncio
async def test_candidate_whose_unit_appears_is_forgotten(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree, gc: Gc
) -> None:
    # The launch's first unit reaches the list after the first observation: nothing is collected, and once the
    # unit is gone two fresh observations are required.
    await _dead(tree, "L0")
    assert (await clock.run(gc.run_once())).candidates == {"L0"}
    late = (await platform.create(_unit("L0"))).iid
    await clock.advance(W)
    report = await clock.run(gc.run_once())
    assert report.alive == {"L0"} and not report.candidates and not report.removed
    await platform.delete(late)
    await clock.advance(VIS)
    assert (await clock.run(gc.run_once())).candidates == {"L0"}
    assert not (await clock.run(gc.run_once())).removed
    assert "launches/L0" in tree.dirs


@pytest.mark.asyncio
async def test_launch_is_alive_while_only_its_storage_sandbox_remains(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree, gc: Gc
) -> None:
    await _dead(tree, "L0")
    assert (await clock.run(gc.run_once())).candidates == {"L0"}
    storage = await platform.create(_instance("L0", labels.ROLE_STORAGE))
    await clock.advance(W)
    report = await clock.run(gc.run_once())
    assert report.alive == {"L0"} and not report.removed and not report.candidates
    with pytest.raises(FlotillaError, match="refusing to collect"):
        await clock.run(gc.collect("L0"))
    assert _of(platform, "L0") == [storage.iid] and "launches/L0" in tree.dirs
    await platform.delete(storage.iid)
    await clock.advance(VIS)
    assert (await clock.run(gc.run_once())).candidates == {"L0"}
    await clock.advance(W)
    assert (await clock.run(gc.run_once())).removed == {"L0"}
    assert "launches/L0" not in tree.dirs


@pytest.mark.asyncio
async def test_storage_sandbox_is_not_a_launch(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree, gc: Gc
) -> None:
    # A temporary storage sandbox (another gc round) belongs to no launch: neither alive nor a candidate.
    spec = _instance("", labels.ROLE_STORAGE)
    await platform.create(dataclasses.replace(spec, labels={labels.ROLE: labels.ROLE_STORAGE}))
    await clock.advance(VIS)
    report = await clock.run(gc.run_once())
    assert report.alive == frozenset() and not report.candidates and not report.removed


@pytest.mark.asyncio
async def test_leftover_instance_goes_before_the_directory(
    platform: FakePlatform,
    clock: ManualClock,
    tree: SharedTree,
    root: FileRoot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The sweep by launch label must delete even an instance without a role before removing the directory.
    await _dead(tree, "L0")
    leftover = (await platform.create(_leftover("L0"))).iid
    await clock.advance(VIS)
    order: list[str] = []
    original_delete, original_remove = platform.delete, root.remove

    async def delete(iid: str) -> None:
        order.append(f"delete {iid}")
        await original_delete(iid)

    async def remove(key: str) -> None:
        order.append(f"rm {key}")
        await original_remove(key)

    monkeypatch.setattr(platform, "delete", delete)
    monkeypatch.setattr(root, "remove", remove)
    gc = Gc(platform, clock, root, Deleter(platform, clock), window_s=W)
    await clock.run(gc.run_once())
    await clock.advance(W)
    assert (await clock.run(gc.run_once())).removed == {"L0"}
    # (Storage sandboxes of each operation come and go in between.)
    assert [step for step in order if step in (f"delete {leftover}", "rm launches/L0")] == [
        f"delete {leftover}",
        "rm launches/L0",
    ]
    assert "launches/L0" not in tree.dirs


@pytest.mark.asyncio
async def test_undeletable_leftover_keeps_directory(
    platform: FakePlatform,
    clock: ManualClock,
    tree: SharedTree,
    root: FileRoot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _dead(tree, "L0")
    stuck = (await platform.create(_leftover("L0"))).iid
    await clock.advance(VIS)
    gc = Gc(platform, clock, root, Deleter(platform, clock, retry_deadline_s=30.0), window_s=W)
    original = platform.delete

    async def delete(iid: str) -> None:
        if iid == stuck:
            raise _err()
        await original(iid)

    monkeypatch.setattr(platform, "delete", delete)
    await clock.run(gc.run_once())
    await clock.advance(W)
    report = await clock.run(gc.run_once())
    assert report.pending == {"L0"} and not report.removed
    assert "launches/L0" in tree.dirs  # the directory is gc's only way to find it; keep it until all instances are gone
    monkeypatch.setattr(platform, "delete", original)
    assert (await clock.run(gc.run_once())).removed == {"L0"}  # next round finishes without waiting for W again
    assert "launches/L0" not in tree.dirs


@pytest.mark.asyncio
async def test_listing_units_failure_aborts_round(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree, gc: Gc
) -> None:
    # Failing to list units is not "no unit": the round is abandoned before anything is collected.
    await _dead(tree, "L0")
    await clock.run(gc.run_once())
    await clock.advance(W)
    platform.inject_fault("list", _err())
    deletes = platform.calls["delete"]
    with pytest.raises(FlotillaError):
        await clock.run(gc.run_once())
    assert "launches/L0" in tree.dirs and platform.calls["delete"] == deletes
    platform.clear_faults()
    assert (await clock.run(gc.run_once())).removed == {"L0"}  # the round is simply run again


class _RefusingRoot(LocalRoot):
    async def list(self, key: str) -> list[str]:
        raise _err()


@pytest.mark.asyncio
async def test_listing_directories_failure_aborts_round(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree, gc: Gc, tmp_path: Path
) -> None:
    # Failing to list directories is not "no launch": nothing is swept against an incomplete picture.
    await _dead(tree, "L0")
    stuck = (await platform.create(_leftover("L0"))).iid
    await clock.advance(VIS)
    await clock.run(gc.run_once())
    await clock.advance(W)
    gc.root = _RefusingRoot(tmp_path)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(gc.run_once())
    assert exc.value.stage == "run"  # attributed by gc: the root raises without a stage
    assert _of(platform, "L0") == [stuck] and "launches/L0" in tree.dirs


# ───────────────────────────── gc --launch ─────────────────────────────


@pytest.mark.asyncio
async def test_collect_launch_skips_waiting(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree, gc: Gc
) -> None:
    await _dead(tree, "L0")
    assert await clock.run(gc.collect("L0"))
    assert "launches/L0" not in tree.dirs


@pytest.mark.asyncio
async def test_collect_launch_refuses_while_units_are_listed(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree, gc: Gc
) -> None:
    tree.dirs.update({LAUNCHES, "launches/L0"})
    unit = (await platform.create(_unit("L0"))).iid
    await clock.advance(VIS)
    with pytest.raises(FlotillaError) as exc:
        await clock.run(gc.collect("L0"))
    assert exc.value.category is ErrorCategory.INVALID and not exc.value.retryable
    assert _of(platform, "L0") == [unit] and "launches/L0" in tree.dirs


@pytest.mark.asyncio
async def test_collect_launch_sweeps_its_leftover_storage_sandbox(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree, gc: Gc
) -> None:
    # The operator confirmed the owner exited; a storage sandbox it left behind is swept, not a reason to refuse.
    await _dead(tree, "L0")
    await platform.create(_instance("L0", labels.ROLE_STORAGE))
    await clock.advance(VIS)
    assert await clock.run(gc.collect("L0"))
    assert _of(platform, "L0") == [] and "launches/L0" not in tree.dirs


@pytest.mark.asyncio
async def test_collect_launch_waits_out_the_visibility_delay(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree, gc: Gc
) -> None:
    # The process just exited and its last create request just reached the platform, not yet listed: --launch has
    # no second observation, so it must wait out the visibility delay before concluding.
    await _dead(tree, "L0")
    straggler = await platform.create(_unit("L0"))
    start = clock.monotonic()
    assert await clock.run(gc.collect("L0"))
    assert straggler.iid not in _of(platform, "L0")
    assert clock.monotonic() - start >= VIS
    assert tree.events[-1] == "rm launches/L0"


# ───────────────────────────── roots ─────────────────────────────


@pytest.mark.asyncio
async def test_platform_only_mode_cannot_discover_abandoned_directories(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree
) -> None:
    gc = Gc(platform, clock, None, Deleter(platform, clock), window_s=W)
    tree.dirs.update({LAUNCHES, "launches/L0", "launches/L0/t1"})
    unit = (await platform.create(_unit("L0"))).iid
    await clock.advance(VIS)
    report = await clock.run(gc.run_once())
    assert report.mode == "platform" and report.alive == {"L0"} and not report.candidates
    await platform.delete(unit)
    await clock.advance(VIS + W)
    report = await clock.run(gc.run_once())
    assert report.alive == frozenset() and not report.candidates and not report.directories_skipped
    assert "launches/L0" in tree.dirs


@pytest.mark.asyncio
async def test_platform_only_round_sweeps_what_earlier_rounds_tracked(
    platform: FakePlatform, clock: ManualClock, tree: SharedTree, gc: Gc
) -> None:
    # Storage became unavailable between the two observations: the instances still go, the directory is reported
    # as left behind.
    await _dead(tree, "L0")
    await platform.create(_leftover("L0"))
    await clock.advance(VIS)
    assert (await clock.run(gc.run_once())).candidates == {"L0"}
    gc.root = None
    await clock.advance(W)
    report = await clock.run(gc.run_once())
    assert report.mode == "platform" and report.directories_skipped == {"L0"} and not report.removed
    assert _of(platform, "L0") == [] and "launches/L0" in tree.dirs
    assert not (await clock.run(gc.run_once())).directories_skipped  # nothing left to track


@pytest.mark.asyncio
async def test_gc_over_a_local_root(platform: FakePlatform, clock: ManualClock, tmp_path: Path) -> None:
    (tmp_path / "launches" / "L0").mkdir(parents=True)
    gc = Gc(platform, clock, LocalRoot(tmp_path), Deleter(platform, clock), window_s=W)
    assert (await clock.run(gc.run_once())).candidates == {"L0"}
    await clock.advance(W)
    assert (await clock.run(gc.run_once())).removed == {"L0"}
    assert not (tmp_path / "launches" / "L0").exists()
