"""The built-in Oracle harness on the fake platform: upload, environment, identity, exit status, log."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from flotilla import Flotilla
from flotilla.compose.harbor_source import task_environments
from flotilla.config import PlatformConfig
from flotilla.flow.oracle import OracleHarness
from flotilla.models.task import ActorSpec
from flotilla.platform.base import ExecResult, InstanceHandle, ProcessSpec
from flotilla.testing.planning import planned_task
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as runtime_deployment
from flotilla.testing.task import TaskHarness, prepared_source

deployment = runtime_deployment

ACTOR = ActorSpec(
    name="main", service="main", instruction="", timeout_sec=None, user="1000:1000", env={"A": "1"}, workdir="/app"
)


def _task(tmp_path: Path, *, solve: bool = True) -> Path:
    path = prepared_source(tmp_path, name="oracle", verifier=False, shared_verifier=True)
    (path / "solution").mkdir()
    if solve:
        (path / "solution/solve.sh").write_text("#!/bin/bash\necho solved\n")
    (path / "solution/notes.txt").write_text("not for the sandbox")
    (path / "solution/.harborignore").write_text("notes.txt\n")
    with (path / "task.toml").open("a") as toml:
        toml.write('\n[solution.env]\nTOKEN = "${ORACLE_TOKEN}"\n')
    return path


async def _run(
    tmp_path: Path, deployment: tuple[PlatformConfig, FakePlatform, SharedTree], monkeypatch: Any, exit_code: int
) -> tuple[str, dict[str, Any]]:
    cfg, platform, _ = deployment
    files = TaskHarness(platform, monkeypatch)
    commands: list[tuple[str, ...]] = []
    previous = platform.exec_handler

    def execute(iid: str, proc: ProcessSpec) -> ExecResult:
        if proc.argv[0] in ("mkdir", "chown", "chmod"):
            commands.append(proc.argv)
            return ExecResult(0, b"", b"")
        return previous(iid, proc)

    platform.set_exec_handler(execute)
    spawned: dict[str, Any] = {}
    original = platform.spawn

    async def spawn(handle: InstanceHandle, proc: ProcessSpec, **kwargs: Any) -> str:
        pid = await original(handle, proc, **kwargs)
        spawned.update(iid=handle.iid, proc=proc, commands=commands)
        files.write(handle.iid, "/logs/agent/oracle.txt", b"solved\n")
        platform.finish_process(handle.iid, pid, exit_code)
        return pid

    monkeypatch.setattr(platform, "spawn", spawn)
    monkeypatch.setenv("ORACLE_TOKEN", "t0k")
    path = _task(tmp_path)
    async with Flotilla(config=cfg) as fleet:
        env = await fleet.open(planned_task(path, cfg, environments=task_environments)["main"])
        report = await OracleHarness(path).run(ACTOR, env.service("main"), tmp_path / "out")
        spawned["files"] = files.files
        await env.release()
    return report.reason, spawned


@pytest.mark.asyncio
async def test_oracle_runs_the_selected_solution_as_the_actor(
    tmp_path: Path, deployment: tuple[PlatformConfig, FakePlatform, SharedTree], monkeypatch: pytest.MonkeyPatch
) -> None:
    reason, spawned = await _run(tmp_path, deployment, monkeypatch, 0)
    assert reason == "completed"
    proc, iid = spawned["proc"], spawned["iid"]
    assert proc.argv == ("bash", "-c", "/solution/solve.sh > /logs/agent/oracle.txt 2>&1")
    assert (proc.uid, proc.gid, proc.cwd) == (1000, 1000, "/app")
    assert {"A": "1", "DEBIAN_FRONTEND": "noninteractive", "TOKEN": "t0k"}.items() <= dict(proc.env).items()
    assert ("chmod", "+x", "/solution/solve.sh") in spawned["commands"]
    assert (iid, "/solution/solve.sh") in spawned["files"]
    assert (iid, "/solution/notes.txt") not in spawned["files"]  # excluded by .harborignore
    assert (tmp_path / "out/oracle.txt").read_bytes() == b"solved\n"


@pytest.mark.asyncio
async def test_a_failing_solution_is_reported_failed(
    tmp_path: Path, deployment: tuple[PlatformConfig, FakePlatform, SharedTree], monkeypatch: pytest.MonkeyPatch
) -> None:
    reason, _ = await _run(tmp_path, deployment, monkeypatch, 3)
    assert reason == "failed"


@pytest.mark.asyncio
async def test_a_task_without_solve_sh_is_refused(tmp_path: Path) -> None:
    path = _task(tmp_path, solve=False)
    with pytest.raises(FileNotFoundError, match=r"solve\.sh"):
        await OracleHarness(path).run(ACTOR, None, tmp_path / "out")  # type: ignore[arg-type]
