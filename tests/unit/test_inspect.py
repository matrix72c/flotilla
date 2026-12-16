"""Checking a set of tasks before anything is created: what `flotilla inspect` reports, and from where."""

from __future__ import annotations

from pathlib import Path

import pytest

from flotilla.client import Flotilla
from flotilla.compose.plan_task import ImageConfigSource
from flotilla.flow.run import RunConfig
from flotilla.inspect import TaskReport, sources_of
from flotilla.inspect import inspect_source as inspect_with
from flotilla.testing.config import config
from flotilla.testing.planning import APP, DIGEST2, FakeConfigs
from flotilla.testing.planning import _task as _environment

PLANNING = RunConfig(run_id="inspect", output_dir=Path("."))


def _task(root: Path, name: str, **kwargs: str) -> Path:
    """A whole task: the environment fixture plus the instruction and the test a run needs."""
    path = _environment(root, name, **kwargs)
    (path / "instruction.md").write_text("Do it.\n")
    (path / "tests").mkdir()
    (path / "tests/test.sh").write_text("#!/bin/sh\nexit 0\n")
    return path


def inspect_source(path: Path, configs: ImageConfigSource) -> TaskReport:
    client = Flotilla(config())
    client._configs = configs
    return inspect_with(client, path, PLANNING)


def _tasks(root: Path) -> Path:
    """A root of three task directories: one plain, one with a peer, one the dialect refuses."""
    _task(root, "solo", compose=f"services:\n  main:\n    image: {APP}\n")
    _task(root, "pair", compose=f"services:\n  main:\n    image: {APP}\n  db:\n    image: r.io/ns/db@{DIGEST2}\n")
    _task(root, "stray-network", compose=f"services:\n  main:\n    image: {APP}\n    networks: [missing]\n")
    return root


def test_a_task_that_plans_reports_its_services(tmp_path: Path) -> None:
    """`planned` is the whole claim: this task would open, with these services."""
    root = _tasks(tmp_path / "tasks")
    report = inspect_source(root / "pair", FakeConfigs())
    assert report.planned and report.services == ("db", "main")
    assert report.task == str(root / "pair") and not report.error


def test_inspect_reports_a_loop_in_the_instruction_path(tmp_path: Path) -> None:
    path = _task(tmp_path, "loop", compose=f"services:\n  main:\n    image: {APP}\n")
    instruction = path / "instruction.md"
    instruction.unlink()
    instruction.symlink_to(instruction)
    report = inspect_source(path, FakeConfigs())
    assert not report.planned and report.origin == "task"
    assert "instruction.md: link loop" in report.error


@pytest.mark.parametrize("binds", ["./seed:/data", "./seed:/data, ./seed:/shared"])
def test_inspect_reports_links_inside_uploads_and_volume_sources(tmp_path: Path, binds: str) -> None:
    path = _task(tmp_path, "bind", compose=f"services:\n  main:\n    image: {APP}\n    volumes: [{binds}]\n")
    seed = path / "environment/seed"
    seed.mkdir()
    (seed / "link").symlink_to(path / "instruction.md")
    report = inspect_source(path, FakeConfigs())
    assert not report.planned and report.origin == "task"
    assert "environment/seed" in report.error and "reject links" in report.error


def test_inspect_ignores_an_escaping_link_in_an_unused_directory(tmp_path: Path) -> None:
    path = _task(tmp_path, "unused", compose=f"services:\n  main:\n    image: {APP}\n")
    unused = path / "environment/unused"
    unused.mkdir()
    (unused / "link").symlink_to(tmp_path)
    assert inspect_source(path, FakeConfigs()).planned


def test_inspect_checks_only_the_tests_the_builtin_verifier_uploads(tmp_path: Path) -> None:
    path = _task(tmp_path, "tests-upload", toml=f'[environment]\ndocker_image="{APP}"')
    (path / "tests/link").symlink_to(path / "instruction.md")
    report = inspect_source(path, FakeConfigs())
    assert not report.planned and report.origin == "task"
    assert "tests" in report.error and "reject links" in report.error
    (path / "tests/.harborignore").write_text("link\n")
    assert inspect_source(path, FakeConfigs()).planned
    (path / "tests/.harborignore").unlink()
    (path / "task.toml").write_text(
        f'[environment]\ndocker_image="{APP}"\n[verifier.environment]\ndocker_image="{APP}"'
    )
    assert inspect_source(path, FakeConfigs()).planned


def test_a_refused_field_is_reported_without_reaching_the_registry(tmp_path: Path) -> None:
    """A field the dialect refuses costs no network: the scan runs before anything is read."""
    root = _tasks(tmp_path / "tasks")
    configs = FakeConfigs()
    report = inspect_source(root / "stray-network", configs)
    assert not report.planned and report.origin == "task"
    assert "networks" in report.error
    assert configs.reads == []  # nothing left the machine for a task already known to fail


def test_separate_verifier_requirements_use_its_own_main(tmp_path: Path) -> None:
    path = _task(
        tmp_path,
        "single",
        toml=f'[environment]\ndocker_image="{APP}"\nos="linux"\n[verifier.environment]\ndocker_image="{APP}"\nstorage_mb=256',
    )
    report = inspect_source(path, FakeConfigs())
    assert not report.planned and report.origin == "platform"
    assert "main: deployment cannot set storage_mb" in report.error


def test_an_unreadable_task_is_a_report_not_an_exception(tmp_path: Path) -> None:
    """One malformed task must not hide the rest of a set, so nothing raises."""
    root = tmp_path / "tasks"
    broken = _task(root, "broken", compose=f"services:\n  main:\n    image: {APP}\n")
    (broken / "task.toml").write_text("[task\n")
    report = inspect_source(broken, FakeConfigs())
    assert not report.planned and report.error
    assert "broken" in report.task


def test_a_registry_failure_is_reported_against_the_task(tmp_path: Path) -> None:
    """A config the registry will not serve fails that task, not the whole pass."""
    root = _tasks(tmp_path / "tasks")

    class Refusing(FakeConfigs):
        def resolve(self, image: str) -> tuple[str, dict[str, object]]:
            raise OSError("registry unreachable")

    report = inspect_source(root / "solo", Refusing())
    assert not report.planned and "OSError" in report.error


def test_planning_fills_the_image_config_cache(tmp_path: Path) -> None:
    """Checking a set of tasks warms the cache a run then uses, because planning is what fills it."""
    root = _tasks(tmp_path / "tasks")
    configs = FakeConfigs()
    client = Flotilla(config())
    client._configs = configs
    for name in ("solo", "pair"):
        assert inspect_with(client, root / name, PLANNING).planned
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
        ("tty: true", "tty", True),
    ],
)
def test_inspect_reports_blockers_before_create(tmp_path: Path, field: str, message: str, reads_image: bool) -> None:
    path = _task(tmp_path, "test", compose=f"services:\n  main:\n    image: {APP}\n    {field}\n")
    configs = FakeConfigs()
    report = inspect_source(path, configs)
    assert not report.planned and message in report.error
    assert bool(configs.reads) == reads_image
