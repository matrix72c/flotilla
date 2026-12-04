"""Run the warehouse task's three trusted scripts against local, offline Docker containers."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import NonCallableMock

from flotilla.models.platform import ExecResult
from flotilla.models.task import EnvironmentMode
from flotilla.platform.sandbox_root import BUSYBOX
from flotilla.testing.protocol_task import INSPECT, LEDGER, PICK, write_warehouse_task
from flotilla.verifier import Infra
from flotilla.verifier.ctx import Context, Phase
from flotilla.verifier.load import load_script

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


EVIDENCE = {"desk-a": (PICK, "pick.json"), "desk-b": (INSPECT, "inspect.json"), "warehouse": (LEDGER, "ledger.json")}


class WarehouseService:
    def __init__(self, cli: tuple[str, ...], name: str) -> None:
        self.source = LEDGER if name == "main" else EVIDENCE[name][0]
        self.cli = cli
        self.name = name

    async def exec(
        self,
        argv: list[str],
        *,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
        uid: int | None = None,
        gid: int | None = None,
    ) -> ExecResult:
        assert not env and uid is None and gid is None
        if self.name in ("main", "warehouse") and argv == ["warehouse-cli", "audit", "--ledger", LEDGER]:
            command = argv
        elif argv in ([BUSYBOX, "test", "-e", self.source], [BUSYBOX, "test", "-d", self.source]):
            command = argv[1:]
        else:
            raise AssertionError(f"unexpected {self.name} command: {argv!r}")
        result = subprocess.run(
            ["docker", *self.cli, "exec", "-T", self.name, *command], capture_output=True, timeout=timeout
        )
        return ExecResult(result.returncode, result.stdout, result.stderr)

    async def download_file(self, source: str, target: Path) -> None:
        if source != self.source:
            raise AssertionError(f"unexpected {self.name} evidence source: {source}")
        target.write_bytes(docker(*self.cli, "exec", "-T", self.name, "cat", self.source).stdout)

    async def terminate(self) -> None:
        if self.name not in ("desk-a", "desk-b"):
            raise AssertionError(f"cannot stop {self.name}")
        docker(*self.cli, "stop", "-t", "1", self.name)

    async def write_file(self, path: str, data: bytes, *, mode: int = 0o644) -> None:
        assert self.name in ("warehouse", "main") and path == LEDGER and mode == 0o644
        docker(*self.cli, "exec", "-T", self.name, "tee", LEDGER, data=data)


async def case(root: Path, mode: EnvironmentMode, order: str) -> None:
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

    def context(phase: Phase, cli: tuple[str, ...]) -> Context:
        names = ("main",) if phase == "verify" and mode == "separate" else tuple(EVIDENCE)
        backend = NonCallableMock(spec_set=["service"])
        backend.service.side_effect = {name: WarehouseService(cli, name) for name in names}.__getitem__
        return Context(
            phase,
            backend,
            mode=mode,
            actors={"picker": "desk-a", "inspector": "desk-b"},
            user=None,
            env={},
            artifacts=artifacts,
            deadline=time.monotonic() + 30,
        )

    async def grade(cli: tuple[str, ...]) -> None:
        try:
            result = await load_script(tests / "verify.py", "verify")(context("verify", cli))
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
        await load_script(tests / "setup.py", "setup")(context("setup", cli))
        docker(*cli, "exec", "-T", "warehouse", "chmod", "666", LEDGER)
        docker(*cli, "exec", "-T", "desk-a", "warehouse-cli", "pack", "1" if order == "short" else "2")
        docker(*cli, "exec", "-T", "desk-b", "warehouse-cli", "release")
        if order == "unreadable":
            await WarehouseService(cli, "warehouse").write_file(LEDGER, b"incomplete ledger")
        await load_script(tests / "collect.py", "collect")(context("collect", cli))
        assert {p.name for p in artifacts.iterdir()} == {"pick.json", "inspect.json", "ledger.json", "manifest.json"}
        manifest = json.loads((artifacts / "manifest.json").read_bytes())
        entries = [(e["service"], e["source"], e["destination"], e["type"], e["status"]) for e in manifest]
        assert sorted(entries) == sorted(
            (name, source, f"artifacts/{filename}", "file", "ok") for name, (source, filename) in EVIDENCE.items()
        )
        active = set(docker(*cli, "ps", "--status", "running", "--services").stdout.decode().splitlines())
        if mode == "shared":
            assert active == {"desk-a", "desk-b", "warehouse", "scanner"}
            await grade(cli)
        else:
            assert active == {"warehouse", "scanner"}

    if mode == "separate":
        with group(separate) as cli:
            docker(*cli, "exec", "-T", "main", "test", "!", "-e", LEDGER)
            await grade(cli)


async def main(output: Path) -> None:
    output.mkdir()
    for order in ("correct", "short", "unreadable"):
        for mode in ("shared", "separate"):
            await case(output / mode / order, mode, order)
        for file in (
            "artifacts/pick.json",
            "artifacts/inspect.json",
            "artifacts/ledger.json",
            "artifacts/manifest.json",
            "observed.json",
        ):
            assert (output / "shared" / order / file).read_bytes() == (output / "separate" / order / file).read_bytes()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]).resolve()))
