"""The built-in Oracle: a task's `solution/solve.sh` run as a silent Actor (design 2.7).

Follows Harbor 0.26.0's `OracleAgent` on Linux: the selected `solution/` tree is uploaded to `/solution`,
`solve.sh` runs in the Actor's service with its output in `/logs/agent/oracle.txt`, and that log is copied
into the harness's output directory. Collection and grading are the flow's, as for any Actor.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from pathlib import Path
from time import monotonic

from flotilla.compose.definition import load_definition
from flotilla.flow.harness import ActorReport, HarnessCapabilities
from flotilla.models.harbor import EnvironmentPaths, TaskFileFilter, selected_directory
from flotilla.models.platform import SharedVolume
from flotilla.models.task import ActorSpec
from flotilla.runtime.environment import Service
from flotilla.verifier.harbor_compat import resolve_env_vars

SOLUTION_DIR = "/solution"
LOG = EnvironmentPaths.AGENT_DIR / "oracle.txt"


class OracleHarness:
    """Runs the task's reference solution in place of an agent; `task_dir` is the task the run is for."""

    capabilities = HarnessCapabilities()
    mounts: Sequence[SharedVolume] = ()

    def __init__(self, task_dir: Path) -> None:
        self.task_dir = task_dir

    async def run(self, actor: ActorSpec, service: Service, out: Path) -> ActorReport:
        started = monotonic()
        solution, solve = self.task_dir / "solution", self.task_dir / "solution" / "solve.sh"
        if not solve.is_file():
            raise FileNotFoundError(f"Solution script not found: {solve}")
        files = TaskFileFilter(self.task_dir)
        files.require_included(solve)
        uid, gid = (int(part) for part in str(actor.user).split(":"))
        with selected_directory(files.select(solution)) as staged:
            await service.upload_dir(staged, SOLUTION_DIR, uid=uid, gid=gid)
        script = f"{SOLUTION_DIR}/solve.sh"
        logs = str(EnvironmentPaths.AGENT_DIR)
        await service.exec(["mkdir", "-p", logs], uid=0, gid=0)
        await service.exec(["chown", f"{uid}:{gid}", logs], uid=0, gid=0)
        await service.exec(["chmod", "+x", script], uid=0, gid=0)
        # The task's solution env wins over the Actor's, as Harbor scopes it above the agent overlay.
        env = {
            **actor.env,
            "DEBIAN_FRONTEND": "noninteractive",
            **resolve_env_vars(load_definition(self.task_dir, params={}).config.solution.env),
        }
        process = await service.start_process(
            ["bash", "-c", f"{shlex.quote(script)} > {LOG} 2>&1"], cwd=actor.workdir, env=env, uid=uid, gid=gid
        )
        status = await process.wait()
        out.mkdir(parents=True, exist_ok=True)
        await service.download_file(str(LOG), out / "oracle.txt")
        elapsed = monotonic() - started
        return ActorReport(reason="completed" if status.exit_code == 0 else "failed", duration_sec=elapsed)
