"""Checking a set of tasks before anything is created: what `flotilla inspect` reports, and from where."""

from __future__ import annotations

from pathlib import Path

import pytest

from flotilla.inspect import inspect_source, sources_of
from flotilla.testing.config import config
from flotilla.testing.planning import APP, DIGEST2, FakeConfigs, _task


def _tasks(root: Path) -> Path:
    """A root of three task directories: one plain, one with a peer, one the dialect refuses."""
    _task(root, "solo", compose=f"services:\n  main:\n    image: {APP}\n")
    _task(root, "pair", compose=f"services:\n  main:\n    image: {APP}\n  db:\n    image: r.io/ns/db@{DIGEST2}\n")
    _task(root, "stray-network", compose=f"services:\n  main:\n    image: {APP}\n    networks: [missing]\n")
    return root


def test_a_task_that_plans_reports_its_services(tmp_path: Path) -> None:
    """`planned` is the whole claim: this task would open, with these services."""
    root = _tasks(tmp_path / "tasks")
    report = inspect_source(config(), root / "pair", FakeConfigs())
    assert report.planned and report.services == ("db", "main")
    assert report.task == str(root / "pair") and not report.rejected and not report.error


def test_a_refused_field_is_reported_without_reaching_the_registry(tmp_path: Path) -> None:
    """A field the dialect refuses costs no network: the scan runs before anything is read."""
    root = _tasks(tmp_path / "tasks")
    configs = FakeConfigs()
    report = inspect_source(config(), root / "stray-network", configs)
    assert not report.planned
    assert any("networks" in reason for reason in report.rejected)
    assert configs.reads == []  # nothing left the machine for a task already known to fail


def test_separate_verifier_requirements_use_its_own_main(tmp_path: Path) -> None:
    path = _task(
        tmp_path,
        "single",
        toml=f'[environment]\ndocker_image="{APP}"\nos="linux"\n[verifier.environment]\ndocker_image="{APP}"\nstorage_mb=256',
    )
    report = inspect_source(config(), path, FakeConfigs())
    assert not report.planned and not report.error
    assert len(report.rejected) == 1 and "main: deployment cannot set storage_mb" in report.rejected[0]


def test_an_unreadable_task_is_a_report_not_an_exception(tmp_path: Path) -> None:
    """One malformed task must not hide the rest of a set, so nothing raises."""
    root = tmp_path / "tasks"
    broken = _task(root, "broken", compose=f"services:\n  main:\n    image: {APP}\n")
    (broken / "task.toml").write_text("[task\n")
    report = inspect_source(config(), broken, FakeConfigs())
    assert not report.planned and report.error
    assert "broken" in report.task


def test_a_registry_failure_is_reported_against_the_task(tmp_path: Path) -> None:
    """A config the registry will not serve fails that task, not the whole pass."""
    root = _tasks(tmp_path / "tasks")

    class Refusing(FakeConfigs):
        def resolve(self, image: str) -> tuple[str, dict[str, object]]:
            raise OSError("registry unreachable")

    report = inspect_source(config(), root / "solo", Refusing())
    assert not report.planned and "OSError" in report.error
    assert not report.rejected  # the task itself is fine; the read is what failed


def test_planning_fills_the_image_config_cache(tmp_path: Path) -> None:
    """Checking a set of tasks warms the cache a run then uses, because planning is what fills it."""
    root = _tasks(tmp_path / "tasks")
    configs = FakeConfigs()
    for name in ("solo", "pair"):
        assert inspect_source(config(), root / name, configs).planned
    assert configs.reads.count(APP) == 2  # a real client caches by digest; the fake counts every ask


def test_a_root_enumerates_its_tasks_and_a_task_directory_names_itself(tmp_path: Path) -> None:
    """What a run is given is a task directory or a root holding many, and checking walks the same shape."""
    root = _tasks(tmp_path / "tasks")
    sources = sources_of([str(root)])
    assert sources == [root / "pair", root / "solo", root / "stray-network"]  # find order, stable
    assert sources_of([str(root / "solo")]) == [root / "solo"]


def test_targets_are_required_and_each_must_hold_a_task(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="name a task directory"):
        sources_of([])
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match="no task directory below"):
        sources_of([str(empty)])
    with pytest.raises(ValueError, match="no task directory below"):
        sources_of(["not-a-directory"])


@pytest.mark.parametrize(
    ("field", "message", "reads_image"),
    [
        ("profiles: [test]", "profiles", False),
        ("command: !reset []", "!reset", False),
        ("hostname: worker", "gethostname()", True),
        ("restart: always", "restart policy", True),
    ],
)
def test_inspect_reports_blockers_before_create(tmp_path: Path, field: str, message: str, reads_image: bool) -> None:
    path = _task(tmp_path, "test", compose=f"services:\n  main:\n    image: {APP}\n    {field}\n")
    configs = FakeConfigs()
    report = inspect_source(config(), path, configs)
    assert not report.planned and not report.error
    assert any(message in reason for reason in report.rejected)
    assert bool(configs.reads) == reads_image
