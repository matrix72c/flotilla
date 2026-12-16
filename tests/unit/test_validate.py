"""Dataset validation by planning and upload checks, and by running on the fake platform."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from flotilla.cli import main
from flotilla.client import Flotilla
from flotilla.compose.plan_task import ImageConfigSource
from flotilla.config import PlatformConfig
from flotilla.flow.run import RunConfig
from flotilla.flow.verdict import Verdict
from flotilla.runtime.types import CleanupReport
from flotilla.testing.config import config, toml_file
from flotilla.testing.planning import APP, DIGEST2, FakeConfigs
from flotilla.testing.planning import _task as _environment
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as deployment
from flotilla.validate import TaskReport, sources_of
from flotilla.validate import validate_source as validate_with

PLANNING = RunConfig(run_id="validate", output_dir=Path("."))


def _task(root: Path, name: str, **kwargs: str) -> Path:
    """A whole task: the environment fixture plus the instruction and the test a run needs."""
    path = _environment(root, name, **kwargs)
    (path / "instruction.md").write_text("Do it.\n")
    (path / "tests").mkdir()
    (path / "tests/test.sh").write_text("#!/bin/sh\nexit 0\n")
    return path


def validate_source(path: Path, configs: ImageConfigSource) -> TaskReport:
    client = Flotilla(config())
    client._configs = configs
    return validate_with(client, path, PLANNING)


def _tasks(root: Path) -> Path:
    """A root of three task directories: one plain, one with a peer, one the dialect refuses."""
    _task(root, "solo", compose=f"services:\n  main:\n    image: {APP}\n")
    _task(root, "pair", compose=f"services:\n  main:\n    image: {APP}\n  db:\n    image: r.io/ns/db@{DIGEST2}\n")
    _task(root, "stray-network", compose=f"services:\n  main:\n    image: {APP}\n    networks: [missing]\n")
    return root


def test_a_task_that_plans_reports_its_services(tmp_path: Path) -> None:
    """`passed` is the whole claim: this task would open, with these services."""
    root = _tasks(tmp_path / "tasks")
    report = validate_source(root / "pair", FakeConfigs())
    assert report.passed and report.services == ("db", "main")
    assert report.task == str(root / "pair") and not report.error


def test_validate_reports_a_loop_in_the_instruction_path(tmp_path: Path) -> None:
    path = _task(tmp_path, "loop", compose=f"services:\n  main:\n    image: {APP}\n")
    instruction = path / "instruction.md"
    instruction.unlink()
    instruction.symlink_to(instruction)
    report = validate_source(path, FakeConfigs())
    assert not report.passed and report.origin == "task"
    assert "instruction.md: link loop" in report.error


@pytest.mark.parametrize("binds", ["./seed:/data", "./seed:/data, ./seed:/shared"])
def test_validate_reports_links_inside_uploads_and_volume_sources(tmp_path: Path, binds: str) -> None:
    path = _task(tmp_path, "bind", compose=f"services:\n  main:\n    image: {APP}\n    volumes: [{binds}]\n")
    seed = path / "environment/seed"
    seed.mkdir()
    (seed / "link").symlink_to(path / "instruction.md")
    report = validate_source(path, FakeConfigs())
    assert not report.passed and report.origin == "task"
    assert "environment/seed" in report.error and "reject links" in report.error


def test_validate_ignores_an_escaping_link_in_an_unused_directory(tmp_path: Path) -> None:
    path = _task(tmp_path, "unused", compose=f"services:\n  main:\n    image: {APP}\n")
    unused = path / "environment/unused"
    unused.mkdir()
    (unused / "link").symlink_to(tmp_path)
    assert validate_source(path, FakeConfigs()).passed


def test_validate_checks_only_the_tests_the_builtin_verifier_uploads(tmp_path: Path) -> None:
    path = _task(tmp_path, "tests-upload", toml=f'[environment]\ndocker_image="{APP}"')
    (path / "tests/link").symlink_to(path / "instruction.md")
    report = validate_source(path, FakeConfigs())
    assert not report.passed and report.origin == "task"
    assert "tests" in report.error and "reject links" in report.error
    (path / "tests/.harborignore").write_text("link\n")
    assert validate_source(path, FakeConfigs()).passed
    (path / "tests/.harborignore").unlink()
    (path / "task.toml").write_text(
        f'[environment]\ndocker_image="{APP}"\n[verifier.environment]\ndocker_image="{APP}"'
    )
    assert validate_source(path, FakeConfigs()).passed


def test_a_refused_field_is_reported_without_reaching_the_registry(tmp_path: Path) -> None:
    """A field the dialect refuses costs no network: the scan runs before anything is read."""
    root = _tasks(tmp_path / "tasks")
    configs = FakeConfigs()
    report = validate_source(root / "stray-network", configs)
    assert not report.passed and report.origin == "task"
    assert "networks" in report.error
    assert configs.reads == []  # nothing left the machine for a task already known to fail


def test_separate_verifier_requirements_use_its_own_main(tmp_path: Path) -> None:
    path = _task(
        tmp_path,
        "single",
        toml=f'[environment]\ndocker_image="{APP}"\nos="linux"\n[verifier.environment]\ndocker_image="{APP}"\nstorage_mb=256',
    )
    report = validate_source(path, FakeConfigs())
    assert not report.passed and report.origin == "platform"
    assert "main: deployment cannot set storage_mb" in report.error


def test_an_unreadable_task_is_a_report_not_an_exception(tmp_path: Path) -> None:
    """One malformed task must not hide the rest of a set, so nothing raises."""
    root = tmp_path / "tasks"
    broken = _task(root, "broken", compose=f"services:\n  main:\n    image: {APP}\n")
    (broken / "task.toml").write_text("[task\n")
    report = validate_source(broken, FakeConfigs())
    assert not report.passed and report.error
    assert "broken" in report.task


def test_a_registry_failure_is_reported_against_the_task(tmp_path: Path) -> None:
    """A config the registry will not serve fails that task, not the whole pass."""
    root = _tasks(tmp_path / "tasks")

    class Refusing(FakeConfigs):
        def resolve(self, image: str) -> tuple[str, dict[str, object]]:
            raise OSError("registry unreachable")

    report = validate_source(root / "solo", Refusing())
    assert not report.passed and report.origin == "platform"
    assert report.error == "registry unreachable"


def test_planning_fills_the_image_config_cache(tmp_path: Path) -> None:
    """Checking a set of tasks warms the cache a run then uses, because planning is what fills it."""
    root = _tasks(tmp_path / "tasks")
    configs = FakeConfigs()
    client = Flotilla(config())
    client._configs = configs
    for name in ("solo", "pair"):
        assert validate_with(client, root / name, PLANNING).passed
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
    with pytest.raises(FileNotFoundError):
        sources_of([str(tmp_path / "missing")])


@pytest.mark.parametrize(
    ("field", "message", "reads_image"),
    [
        ("profiles: [test]", "profiles", False),
        ("command: !reset []", "!reset", False),
        ("hostname: worker", "gethostname()", True),
    ],
)
def test_validate_reports_blockers_before_create(tmp_path: Path, field: str, message: str, reads_image: bool) -> None:
    path = _task(tmp_path, "test", compose=f"services:\n  main:\n    image: {APP}\n    {field}\n")
    configs = FakeConfigs()
    report = validate_source(path, configs)
    assert not report.passed and message in report.error
    assert bool(configs.reads) == reads_image


@pytest.fixture
def platform_path(tmp_path: Path, deployment: tuple[PlatformConfig, FakePlatform, SharedTree]) -> str:
    return str(toml_file(deployment[0], tmp_path / "platform.toml"))


def test_validate_passes_params_to_planning(
    tmp_path: Path, platform_path: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _task(tmp_path, "param", toml=f'[environment]\ndocker_image="{APP}"\nenv = {{ KEY = "${{VAR}}" }}')
    command = ["validate", str(path), "--config", platform_path]
    assert main(command) == 1
    assert "${VAR}" in capsys.readouterr().out
    assert main([*command, "--param", "VAR=x", "--param", "OTHER=a=b"]) == 0


def _graded(root: Path, name: str) -> Path:
    task = _task(root, name, toml=f'[environment]\ndocker_image="{APP}"')
    (task / "tests/verify.py").write_text('async def verify(ctx):\n    return ctx.result({"reward": 0})\n')
    return task


def test_runtime_reports_repeated_attempts_in_job_order(
    tmp_path: Path, platform_path: str, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = _task(tmp_path, "broken", toml="[invalid")
    graded = _graded(tmp_path, "graded")
    # Only seeding a shared volume emits a prepare event.
    (graded / "environment/seed").mkdir()
    (graded / "environment/docker-compose.yaml").write_text("services:\n  main:\n    volumes: [./seed:/a, ./seed:/b]\n")
    command = ["validate", str(broken), str(graded), "--config", platform_path, "--runtime", "--repeat", "2", "--json"]
    assert main(command) == 1
    document = json.loads(capsys.readouterr().out)
    assert (document["passed"], document["failed"]) == (2, 2)
    attempts = document["attempts"]
    assert [(row["task"], row["attempt"]) for row in attempts] == [
        (str(path), index) for path in (broken, graded) for index in range(2)
    ]
    for row in attempts[:2]:
        assert not row["passed"] and row["origin"] == "task" and row["reason"].startswith("Refused: ")
        assert not row["environment"] and not row["stages"]
    for row in attempts[2:]:
        assert row["passed"] and row["status"] == "scored" and row["rewards"] == {"reward": 0}
        assert row["environment"] and row["seconds"] > 0
        assert set(row["stages"]) == {"prepare", "create", "connect", "start"}
    assert attempts[2]["environment"] != attempts[3]["environment"]


def test_runtime_reports_a_failed_verdict_and_continues(
    tmp_path: Path, platform_path: str, capsys: pytest.CaptureFixture[str]
) -> None:
    failing = _graded(tmp_path, "failing")
    (failing / "tests/verify.py").write_text('async def verify(ctx):\n    raise ValueError("bad test")\n')
    graded = _graded(tmp_path, "graded")
    out = tmp_path / "report.json"
    assert main(["validate", str(failing), str(graded), "--config", platform_path, "--runtime", "--out", str(out)]) == 1
    failed, passed = json.loads(out.read_text())["attempts"]
    assert not failed["passed"] and failed["phase"] == "verify" and failed["origin"] == "task"
    assert "bad test" in failed["reason"] and passed["passed"]
    progress = capsys.readouterr().out
    assert f"FAIL {failing} #0" in progress and f"\n    {failed['reason']}" in progress
    assert f"ok {graded} #0" in progress and f"reward=0 env={passed['environment']}" in progress


def test_runtime_limits_concurrency_and_merges_startup(
    tmp_path: Path, platform_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _graded(tmp_path, "graded")
    overrides = tmp_path / "run.toml"
    overrides.write_text("[environment]\nbuild_timeout_sec = 1\ncpus = 2\n")
    active = peak = 0
    together = asyncio.Event()
    outputs: set[Path] = set()
    run = Flotilla.run

    async def tracked(self: Flotilla, task: Path, config: RunConfig) -> Verdict:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if active == 2:
                together.set()
            await asyncio.wait_for(together.wait(), timeout=2)
            assert config.config["environment"] == {"build_timeout_sec": 12.5, "cpus": 2}
            assert config.output_dir.name == config.run_id and config.run_id.startswith("validate-")
            outputs.add(config.output_dir)
            return await run(self, task, config)
        finally:
            active -= 1

    monkeypatch.setattr(Flotilla, "run", tracked)
    command = ["validate", str(task), "--config", platform_path, "--run-config", str(overrides), "--runtime"]
    assert main([*command, "--startup", "12.5", "--concurrency", "2", "--repeat", "4"]) == 0
    assert peak == 2
    assert len(outputs) == 4 and len({path.parent for path in outputs}) == 1
    assert not any(path.parent.exists() for path in outputs)


def test_runtime_fails_on_incomplete_cleanup(
    tmp_path: Path, platform_path: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    task = _graded(tmp_path, "graded")
    close = Flotilla.close

    async def incomplete(self: Flotilla) -> CleanupReport:
        await close(self)
        return CleanupReport("leftover", 0, uncertain=True)

    monkeypatch.setattr(Flotilla, "close", incomplete)
    assert main(["validate", str(task), "--config", platform_path, "--runtime", "--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["passed"] == 1
    assert "leftover" in captured.err and "uncertain=True" in captured.err


def test_validate_groups_a_failure_shared_by_many_tasks_and_takes_the_run_network(
    tmp_path: Path, platform_path: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("a", "b", "c", "d"):
        _task(tmp_path / "tasks", name, toml=f'[environment]\ndocker_image="{APP}"\nenv = {{ KEY = "${{VAR}}" }}')
    command = ["validate", str(tmp_path / "tasks"), "--config", platform_path, "--concurrency", "4"]
    assert main(command) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("4 tasks: ") and "${VAR}" in out[0]
    assert out[1].endswith("(1 more)")
    assert out[2] == "0 of 4 tasks would open"
    network = ["--default-network", "allowlist", "--add-host", "gw.example", "--param", "VAR=x"]
    assert main([*command, *network]) == 0
