"""Reading Harbor task directories and `task.toml`-level classification (`flotilla.compose.task`), plus the
`flotilla inspect` CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from flotilla.cli import main
from flotilla.compose.scan import scan
from flotilla.compose.task import TaskError, find_tasks, load_task
from flotilla.config import PlatformConfig
from flotilla.registry import ImageConfigs
from flotilla.testing.config import config_data, toml_file

COMPOSE = """
services:
  main:
    image: r.io/ns/app:1
  db:
    image: postgres:14
    environment:
      PASSWORD: secret
"""


def _task(
    root: Path,
    name: str,
    toml: str = "",
    compose: str | None = None,
    *,
    image: str | None = "r.io/ns/app:1",
    **files: str,
) -> Path:
    path = root / name
    (path / "environment").mkdir(parents=True)
    if image is not None:  # every task names a published image; building one is out of scope
        declaration = f'docker_image = "{image}"\n'
        toml = (
            toml.replace("[environment]\n", f"[environment]\n{declaration}", 1)
            if "[environment]\n" in toml
            else f"[environment]\n{declaration}{toml}"
        )
    (path / "task.toml").write_text(f'[task]\nname = "ds/{name}"\n{toml}')
    if compose is not None:
        (path / "environment" / "docker-compose.yaml").write_text(compose)
    for rel, text in files.items():
        (path / "environment" / rel).write_text(text)
    return path


def _rejects(path: Path) -> list[str]:
    return [f.path for f in load_task(path).findings if f.kind == "reject"]


# ───────────────────────────── Reading ─────────────────────────────


def test_single_service_from_the_task_toml_image(tmp_path: Path) -> None:
    task = load_task(_task(tmp_path, "solo"))
    assert task.name == "ds/solo"
    assert set(task.project.services) == {"main"}
    assert task.project.services["main"].image == "r.io/ns/app:1"
    assert not task.findings


def test_dockerfile_without_a_declared_image_is_rejected(tmp_path: Path) -> None:
    """Producing the image is a separate job: the task must name one that is already published."""
    path = _task(tmp_path, "src", image=None)
    (path / "environment" / "Dockerfile").write_text("FROM scratch\n")
    rejected = [f.path for f in load_task(path).project.findings if f.kind == "reject"]
    assert "services.main.build" in rejected


def test_unreadable_task(tmp_path: Path) -> None:
    path = _task(tmp_path, "bad")
    (path / "task.toml").write_text("[task\n")
    with pytest.raises(TaskError):
        load_task(path)
    (path / "task.toml").write_text("")
    (path / "environment" / "docker-compose.yaml").write_text("- a list\n")
    with pytest.raises(TaskError):
        load_task(path)


def test_find_tasks_stops_at_task_dirs_and_skips_hidden(tmp_path: Path) -> None:
    a = _task(tmp_path / "set", "a")
    b = _task(tmp_path / "set" / "nested", "b")
    _task(a, "inner")  # things inside a task directory are not treated as tasks
    _task(tmp_path / "set" / ".cache", "hidden")
    assert list(find_tasks([tmp_path])) == [a, b]
    assert list(find_tasks([a])) == [a]


# ───────────────────────────── network_policy ─────────────────────────────


@pytest.mark.parametrize(
    ("toml", "rejected"),
    [
        ("", []),
        ("[environment]\nallow_internet = true\n", []),
        ("[environment]\nallow_internet = false\n", []),
        ('[environment]\nnetwork_mode = "no-network"\n', []),
        ('[environment]\nnetwork_mode = "host"\n', ["task.toml:environment.network_mode"]),
        ('[environment]\nnetwork_mode = "public"\nallow_internet = false\n', []),  # explicit network_mode wins
        ('[agent]\nnetwork_mode = "allowlist"\nallowed_hosts = ["a.com"]\n', []),
        ('[verifier]\nnetwork_mode = "no-network"\n', []),
        ("[verifier.environment]\nallow_internet = false\n", []),
        (
            '[[steps]]\nname = "s"\n[steps.agent]\nnetwork_mode = "no-network"\n',
            [],
        ),
    ],
)
def test_network_policy_supported_modes(tmp_path: Path, toml: str, rejected: list[str]) -> None:
    assert _rejects(_task(tmp_path, "n", toml)) == rejected


# ───────────────────────────── Separate verification mode (section 11) ─────────────────────────────


@pytest.mark.parametrize(
    ("toml", "rejected"),
    [
        # Separate verification and sidecar artifacts are handled by the Harbor adapter.
        ('[verifier]\nenvironment_mode = "separate"\n', []),
        ('[verifier]\nenvironment_mode = "separate"\n[[artifacts]]\nsource = "/x"\n', []),
        (
            '[verifier]\nenvironment_mode = "separate"\n[[artifacts]]\nsource = "/x"\nservice = "web"\n',
            [],
        ),
        ('[verifier.environment]\ncpus = 1\n[[artifacts]]\nsource = "/x"\nservice = "web"\n', []),
        ('[[artifacts]]\nsource = "/x"\nservice = "web"\n', []),  # shared mode needs no stop_service
        (
            '[verifier]\nenvironment_mode = "separate"\n[[verifier.collect]]\ncommand = "dump"\nservice = "db"\n',
            [],
        ),
    ],
)
def test_separate_verifier_artifacts_are_supported(tmp_path: Path, toml: str, rejected: list[str]) -> None:
    assert _rejects(_task(tmp_path, "v", toml)) == rejected


def test_scan_merges_task_and_project_findings(tmp_path: Path) -> None:
    path = _task(tmp_path, "m", '[environment]\nnetwork_mode = "host"\n', compose=COMPOSE)
    task = load_task(path)
    findings = scan(task.project, extra=task.findings)
    assert any(f.path == "task.toml:environment.network_mode" for f in findings if f.kind == "reject")
    assert sorted(task.project.services) == ["db", "main"]


# ───────────────────────────── CLI ─────────────────────────────


def _runnable(path: Path) -> Path:
    """A task a run can take: the instruction and the test besides the environment."""
    (path / "instruction.md").write_text("Do it.\n")
    (path / "tests").mkdir(exist_ok=True)
    (path / "tests/test.sh").write_text("#!/bin/sh\nexit 0\n")
    return path


def test_inspect_reports_every_task_and_fails_on_any_that_would_not_open(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One malformed task does not hide the rest, and the exit status says the dataset is not clean."""
    tasks = tmp_path / "tasks"
    _runnable(_task(tasks, "solo"))
    _runnable(_task(tasks, "multi", compose=COMPOSE))
    _runnable(_task(tasks, "offline", '[environment]\nnetwork_mode = "no-network"\n'))
    _runnable(_task(tasks, "unknown-network", compose="services:\n  main:\n    networks: [missing]\n"))
    (_runnable(_task(tasks, "broken")) / "task.toml").write_text("[task\n")
    out = tmp_path / "report.json"
    deployment = toml_file(
        PlatformConfig.from_mapping(
            {
                "opensandbox": {
                    "endpoint": "http://os.test",
                    "credential_env": "FLOTILLA_CRED",
                    "network": {"sandbox_cidrs": ["10.0.0.0/16"], "platform_cidrs": ["169.254.169.254/32"]},
                },
                "storage": {"host_path": "/mnt/shared"},
            }
        ),
        tmp_path / "platform.toml",
    )
    # Planning reads each image's config; this test is about the report, not the registry.
    monkeypatch.setattr(
        "flotilla.registry.ImageConfigs.resolve", lambda self, image: ("r.io/ns/app@sha256:" + "a" * 64, {})
    )
    assert main(["inspect", str(tasks), "--config", str(deployment), "--out", str(out)]) == 1
    document = json.loads(out.read_text())
    outcomes = {row["task"].rsplit("/", 1)[1]: row["planned"] for row in document["tasks"]}
    assert outcomes == {
        "broken": False,
        "multi": True,
        "offline": True,
        "solo": True,
        "unknown-network": False,
    }
    assert (document["planned"], document["failed"]) == (3, 2)
    summary = capsys.readouterr().out
    # Only the failures are named, each with why; the rest is one count.
    assert "broken" in summary and "unknown-network" in summary and "solo" not in summary
    assert "3 of 5 tasks would open" in summary
    # A run config is planned over every task, as a run would apply it.
    overrides = tmp_path / "run.toml"
    overrides.write_text("[environment]\nstorage_mb = 128\n")
    assert main(["inspect", str(tasks / "solo"), "--config", str(deployment), "--run-config", str(overrides)]) == 1
    assert "storage_mb" in capsys.readouterr().out


def test_inspect_closes_the_image_configs_it_asked_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`inspect` creates nothing and leaves nothing open: the reader it asked the backend for is closed afterwards."""
    tasks = tmp_path / "tasks"
    _runnable(_task(tasks, "solo"))
    deployment = toml_file(PlatformConfig.from_mapping(config_data()), tmp_path / "platform.toml")
    closed: list[str] = []

    class Counting(ImageConfigs):
        def close(self) -> None:
            closed.append("closed")
            super().close()

    monkeypatch.setattr(PlatformConfig, "image_configs", lambda self: Counting())
    monkeypatch.setattr(
        "flotilla.registry.ImageConfigs.resolve", lambda self, image: ("r.io/ns/app@sha256:" + "a" * 64, {})
    )
    assert main(["inspect", str(tasks), "--config", str(deployment)]) == 0
    assert closed == ["closed"]
