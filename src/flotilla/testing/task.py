"""A fake-platform harness for task-environment contract tests: transfer and grading.

`FakePlatform` models a shared tree but not a unit's own filesystem, and a unit answers
only what the runtime's own startup bookkeeping asks. A task environment needs more than
that: the tar-based directory transfers in both directions, and a grading command that
reads what the transfers delivered. This module installs those, so a downstream test can
drive a real environment -- open, transfer, grade -- with no platform, no registry, and
no network.
"""

from __future__ import annotations

import io
import shutil
import tarfile
from pathlib import Path
from typing import Any

import pytest

from flotilla.core import labels
from flotilla.dataset import Dataset
from flotilla.models.plan import TaskSource
from flotilla.platform.base import ExecResult, InstanceHandle, ProcessSpec
from flotilla.testing.planning import APP, DATASET_ROOT
from flotilla.testing.platform import FakePlatform, SharedTree

#: The grading command `flotilla.compose.verification` derives for a task that ships `tests/`.
VERIFY_COMMAND = ("bash", "/tests/test.sh")

#: Harbor's conventional artifact directory: where the agent leaves what grading reads.
ARTIFACTS_DIR = "/logs/artifacts"

#: Where Harbor's verifier writes the reward it is graded on.
REWARD_PATH = "/logs/verifier/reward.txt"


def write_task(base: Path, *, image: str = APP, verifier: bool = True, shared_verifier: bool = False) -> Path:
    """Write one published task directory: a read-only bind input, an instruction, hidden tests.

    `verifier` gives the task a separate verifier environment, so grading runs in a second
    environment; `shared_verifier` ships the tests without one, so grading runs in main.
    Neither flag writes tests at all, which leaves a task with no grading contract.
    Returns the dataset root, with the task at `ds/task-a` below it.
    """
    task = base / "ds" / "task-a"
    files = task / "environment" / "input"
    (files / "nested").mkdir(parents=True)
    (files / "data.txt").write_text("static input")
    (task / "instruction.md").write_text("Solve the task.\n")
    config = f'[environment]\ndocker_image = "{image}"\ncpus = 1\nmemory_mb = 128\n'
    if verifier or shared_verifier:
        (task / "tests").mkdir()
        (task / "tests/test.sh").write_text("#!/bin/sh\nexit 0\n")
    if verifier:
        config += '[verifier]\nenvironment_mode = "separate"\nenv = {TASK_TOKEN = "native"}\n'
        # Its own Compose project, so the agent's task input is not in the verifier's sandbox.
        (task / "tests/docker-compose.yaml").write_text(f"services:\n  main:\n    image: {image}\n")
    (task / "task.toml").write_text(config)
    (task / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    volumes:\n      - ./input:/input:ro\n"
    )
    return base


def prepared_source(
    tmp: Path,
    platform: FakePlatform,
    tree: SharedTree,
    *,
    name: str,
    image: str = APP,
    verifier: bool = True,
    shared_verifier: bool = False,
) -> TaskSource:
    """Write one task under `tmp`, publish it on the fake shared tree, and name its source.

    The published copy is separate from the client-side directory, because the two sides of a
    dataset are separate in production too: the client reads the task through the client path
    while the platform mounts what it sees.
    """
    root = write_task(tmp / name, image=image, verifier=verifier, shared_verifier=shared_verifier)
    platform_copy = tmp / f"platform-copy-{name}"
    shutil.copytree(root, platform_copy, symlinks=True)
    stage_dataset(platform, tree, tree.input_key(DATASET_ROOT, name), platform_copy)
    return Dataset(root, name, root=DATASET_ROOT).source("ds/task-a")


def stage_dataset(platform: FakePlatform, tree: SharedTree, key: str, root: Path) -> None:
    """Place a dataset copy on the fake shared storage as tree entries for mount operations."""
    for path in sorted(root.rglob("*")):
        entry = f"{key}/{path.relative_to(root).as_posix()}"
        info = path.lstat()
        if path.is_dir():
            tree.dirs.add(entry)
        else:
            tree.files.add(entry)
            platform.tree_contents[entry] = path.read_bytes()
            tree.modes[entry] = oct(info.st_mode & 0o777)
        tree.owners[entry] = f"{info.st_uid}:{info.st_gid}"


class TaskHarness:
    """Fake-platform shims for a task environment: the in-sandbox file tree and grading.

    Unit side: one file tree per sandbox, written through the real transfer channel (`tar -cf`
    packs it, `write_file` + `tar -xf` unpacks into it, `read_file` serves it), and a grading
    command that reads the artifact the transfers delivered and writes the reward.

    `files` is the modeled tree, keyed `(iid, path)`; `verification_specs` collects each
    grading `ProcessSpec`.
    """

    def __init__(self, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch) -> None:
        self.platform = platform
        self.files: dict[tuple[str, str], bytes] = {}
        self.verification_specs: list[ProcessSpec] = []
        original_exec, original_read = platform.exec, platform.read_file

        async def execute(handle: InstanceHandle, proc: ProcessSpec, **kwargs: Any) -> ExecResult:
            spec = platform.spec_of(handle.iid)
            if spec.labels.get(labels.ROLE) == labels.ROLE_ANCHOR:
                return await original_exec(handle, proc, **kwargs)
            return self._unit_exec(handle.iid, proc)

        async def read(handle: InstanceHandle, path: str, **kwargs: Any) -> bytes:
            data = self.files.get((handle.iid, path))
            if data is not None:
                return data
            return await original_read(handle, path, **kwargs)

        monkeypatch.setattr(platform, "exec", execute)
        monkeypatch.setattr(platform, "read_file", read)

    def stage_dataset(self, key: str, root: Path) -> None:
        """Place a dataset copy on this harness's shared tree."""
        tree = self.platform.shared_tree
        assert tree is not None
        stage_dataset(self.platform, tree, key, root)

    def write(self, iid: str, path: str, data: bytes) -> None:
        """Place a file in one sandbox's modeled tree, as its own process would."""
        self.files[(iid, path)] = data

    def leave_answer(self, agent_iid: str) -> bytes:
        """The agent's graded artifact, on the convention path Harbor's grading reads."""
        answer = b"agent-owned-answer"
        self.write(agent_iid, f"{ARTIFACTS_DIR}/answer.txt", answer)
        return answer

    # unit-side emulation

    def _unit_exec(self, iid: str, proc: ProcessSpec) -> ExecResult:
        argv = proc.argv
        if argv == ("true",):
            return ExecResult(0, b"", b"")
        if len(argv) == 3 and argv[:2] == ("test", "-f"):
            return ExecResult(0 if (iid, argv[2]) in self.files else 1, b"", b"")
        if argv[0] == "/.flotilla/bin/busybox":
            if argv[1:3] == ("tar", "-cf"):
                # download_dir: pack the modeled tree under the source directory.
                self.files[(iid, argv[3])] = self._tar_of(iid, argv[5])
                return ExecResult(0, b"", b"")
            if argv[1:3] == ("tar", "-xf"):
                # upload_dir: the write channel landed the archive; unpack it into the tree.
                data = self.platform.file(iid, argv[3])
                assert data is not None, f"transfer archive {argv[3]} was never written"
                self._extract(iid, data, argv[5])
                return ExecResult(0, b"", b"")
            if argv[1] == "id":
                # The Harbor adapter resolves its role identities through the id applet.
                return ExecResult(0, b"0\n", b"")
            if argv[1] == "rm":
                self.files.pop((iid, argv[-1]), None)
                return ExecResult(0, b"", b"")
            if argv[1] in ("mkdir", "chmod", "sh", "true"):
                # mkdir/chmod is the Harbor adapter preparing its log directories; sh -c covers
                # the runtime's own start-up bookkeeping; true is the liveness probe.
                return ExecResult(0, b"", b"")
            raise AssertionError(f"unexpected busybox command: {argv!r}")
        if len(argv) == 3 and argv[1] == "-c" and argv[0].endswith(("bash", "sh")):
            # The Harbor adapter shells every command. Grading is the one that must run end to
            # end, so a shell-wrapped test invocation gets the full VERIFY_COMMAND treatment.
            command = argv[2]
            if "/tests/test.sh" in command and "/logs/verifier" in command:
                return self._grade(iid, proc)
            # Everything else is Harbor's own bookkeeping (reward cleanup, chmod as root).
            return ExecResult(0, b"", b"")
        if argv == VERIFY_COMMAND:
            return self._grade(iid, proc)
        raise AssertionError(f"unexpected unit execution: {argv!r}")

    def _grade(self, iid: str, proc: ProcessSpec) -> ExecResult:
        self.verification_specs.append(proc)
        answer = self.files.get((iid, f"{ARTIFACTS_DIR}/answer.txt"))
        assert answer is not None, "grading did not receive the agent artifact"
        self.files[(iid, REWARD_PATH)] = b"reward:" + answer
        return ExecResult(0, b"checked\n", b"")

    def _tar_of(self, iid: str, source: str) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            prefix = source.rstrip("/") + "/"
            for (owner, path), payload in sorted(self.files.items()):
                if owner != iid or not path.startswith(prefix):
                    continue
                info = tarfile.TarInfo(path[len(prefix) :])
                info.mode = 0o644
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
        return buffer.getvalue()

    def _extract(self, iid: str, data: bytes, target: str) -> None:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for member in archive:
                assert member.isfile(), f"unexpected archive member: {member.name}"
                stream = archive.extractfile(member)
                assert stream is not None
                self.files[(iid, f"{target.rstrip('/')}/{member.name}")] = stream.read()


__all__ = ["VERIFY_COMMAND", "TaskHarness", "prepared_source", "stage_dataset", "write_task"]
