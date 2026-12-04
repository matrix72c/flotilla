"""Run the warehouse task's three trusted scripts against local, offline Docker containers."""

from __future__ import annotations

import asyncio
import json
import runpy
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from flotilla.models.platform import ExecResult
from flotilla.testing.protocol_task import LEDGER, write_warehouse_task
from flotilla.verifier import Infra, Result

HERE = Path(__file__).resolve().parent


def docker(*args: str, data: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["docker", *args], input=data, stdout=subprocess.PIPE, check=check)


@contextmanager
def group(compose: Path) -> Iterator[tuple[str, ...]]:
    project = f"warehouse-{uuid.uuid4().hex}"
    cli = ("compose", "-p", project, "-f", str(compose))
    try:
        docker(*cli, "up", "-d", "--pull", "never")
        yield cli
    finally:
        docker(*cli, "down", "--volumes", "--timeout", "1")
        assert not docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={project}").stdout.strip()


class WarehouseService:
    def __init__(self, cli: tuple[str, ...], name: str, evidence: Path) -> None:
        self.cli = cli
        self.name = name
        self.evidence = evidence

    async def write_file(self, path: str, data: bytes) -> None:
        assert path == LEDGER
        docker(*self.cli, "exec", "-T", self.name, "tee", LEDGER, data=data)

    async def save(self, path: str, name: str) -> None:
        (self.evidence / name).write_bytes(docker(*self.cli, "exec", "-T", self.name, "cat", path).stdout)

    async def stop(self) -> None:
        docker(*self.cli, "stop", "-t", "1", self.name)

    async def run(self, argv: list[str], *, timeout: int) -> ExecResult:
        assert argv == ["warehouse-cli", "audit", "--ledger", LEDGER]
        cmd = ["docker", *self.cli, "exec", "-T", self.name, "warehouse-cli", "audit", "--ledger", LEDGER]
        result = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
        return ExecResult(result.returncode, result.stdout, result.stderr)


async def case(root: Path, mode: str, order: str) -> None:
    task = write_warehouse_task(root / "task", mode=mode)
    compose = task / "environment/docker-compose.yaml"
    shutil.copyfile(HERE / "compose.yaml", compose)
    executable = task / "environment/warehouse-cli"
    shutil.copyfile(HERE / "warehouse-cli", executable)
    executable.chmod(0o755)
    tests = task / "tests"
    separate = tests / "docker-compose.yaml"
    if mode == "separate":
        shutil.copyfile(HERE / "verifier.yaml", separate)
    artifacts = root / "artifacts"
    artifacts.mkdir()
    ctx = SimpleNamespace(environment_mode=mode, artifact=artifacts.joinpath, result=Result)
    verify = runpy.run_path(str(tests / "verify.py"))["verify"]

    async def grade() -> None:
        try:
            result = await verify(ctx)
        except Infra as exc:
            assert order == "unreadable" and exc.reason.startswith("ledger audit failed:")
            observed = {"status": "infra", "reason": exc.reason}
        else:
            packed = int(order == "correct")
            assert order != "unreadable" and result.rewards == {"packed": packed, "released": 1, "reward": packed}
            assert result.evidence == {"dispatch": "O-73", "box": "B-19", "release": "R-8"}
            observed = {"status": "scored", "rewards": result.rewards, "evidence": result.evidence}
        (root / "observed.json").write_text(json.dumps(observed, indent=2) + "\n")
        print(mode, order, json.dumps(observed), flush=True)

    with group(compose) as cli:
        warehouse = WarehouseService(cli, "warehouse", artifacts)
        ctx.service = {"warehouse": warehouse}.__getitem__
        ctx.actor = {
            name: WarehouseService(cli, desk, artifacts)
            for name, desk in (("picker", "desk-a"), ("inspector", "desk-b"))
        }.__getitem__
        await runpy.run_path(str(tests / "setup.py"))["setup"](ctx)
        docker(*cli, "exec", "-T", "warehouse", "chmod", "666", LEDGER)
        docker(*cli, "exec", "-T", "desk-a", "warehouse-cli", "pack", "1" if order == "short" else "2")
        docker(*cli, "exec", "-T", "desk-b", "warehouse-cli", "release")
        if order == "unreadable":
            await warehouse.write_file(LEDGER, b"incomplete ledger")
        await runpy.run_path(str(tests / "collect.py"))["collect"](ctx)
        assert {p.name for p in artifacts.iterdir()} == {"pick.json", "inspect.json", "ledger.json"}
        active = set(docker(*cli, "ps", "--status", "running", "--services").stdout.decode().splitlines())
        if mode == "shared":
            assert active == {"desk-a", "desk-b", "warehouse", "scanner"}
            await grade()
        else:
            assert active == {"warehouse", "scanner"}

    if mode == "separate":
        with group(separate) as cli:
            docker(*cli, "exec", "-T", "main", "test", "!", "-e", LEDGER)
            ctx.service = {"main": WarehouseService(cli, "main", artifacts)}.__getitem__
            await grade()


async def main(output: Path) -> None:
    output.mkdir()
    for order in ("correct", "short", "unreadable"):
        for mode in ("shared", "separate"):
            await case(output / mode / order, mode, order)
        for file in ("artifacts/pick.json", "artifacts/inspect.json", "artifacts/ledger.json", "observed.json"):
            assert (output / "shared" / order / file).read_bytes() == (output / "separate" / order / file).read_bytes()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]).resolve()))
