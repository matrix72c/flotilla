"""A fake-platform harness for task-environment contract tests: transfer and grading.

`FakePlatform` models a shared tree but not a unit's own filesystem, and a unit answers
only what the runtime's own startup bookkeeping asks. A task environment needs more than
that: the tar-based directory transfers in both directions, and a grading command that
reads what the transfers delivered. This module installs those, so a downstream test can
drive a real environment -- open, transfer, grade -- with no platform, no registry, and
no network.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from flotilla.core import labels
from flotilla.platform.base import ExecResult, InstanceHandle, ProcessSpec
from flotilla.testing.planning import APP
from flotilla.testing.platform import FakePlatform

#: The grading command for a task that ships `tests/`: the hidden tests are staged for the verifier only.
VERIFY_COMMAND = ("bash", "/tests/test.sh")

#: Harbor's conventional artifact directory: where the agent leaves what grading reads.
ARTIFACTS_DIR = "/logs/artifacts"

#: Where Harbor's verifier writes the reward it is graded on.
REWARD_PATH = "/logs/verifier/reward.txt"


def write_task(base: Path, *, image: str = APP, verifier: bool = True, shared_verifier: bool = False) -> Path:
    """Write one task directory: a read-only bind input (a directory and a single file), an
    instruction, hidden tests.

    `verifier` gives the task a separate verifier environment, so grading runs in a second
    environment; `shared_verifier` ships the tests without one, so grading runs in main.
    Neither flag writes tests at all, which leaves a task with no grading contract.
    Returns the base directory, with the task at `ds/task-a` below it.
    """
    task = base / "ds" / "task-a"
    files = task / "environment" / "input"
    (files / "nested").mkdir(parents=True)
    (files / "data.txt").write_text("static input")
    (task / "environment/entry.sh").write_text("#!/bin/sh\nexec /input/test.sh\n")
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
        "services:\n  main:\n    volumes:\n      - ./input:/input:ro\n      - ./entry.sh:/entry.sh:ro\n"
    )
    return base


def prepared_source(
    tmp: Path,
    *,
    name: str,
    image: str = APP,
    verifier: bool = True,
    shared_verifier: bool = False,
) -> Path:
    """Write one task under `tmp` and return its directory: what a run is handed.

    The client reads the task directory itself -- uploads and volume sources both come from
    it -- so there is nothing to stage anywhere else.
    """
    root = write_task(tmp / name, image=image, verifier=verifier, shared_verifier=shared_verifier)
    return root / "ds" / "task-a"


class TaskHarness:
    """Fake-platform shims for a task environment: the in-sandbox file tree and grading.

    Unit side: one file tree per sandbox, written through the platform's file interface
    (`write_file` places uploads file by file, and the fake's `FileRoot` lists and packs it through
    `paths` and `file`), and a grading command that reads the artifact the transfers delivered and
    writes the reward.

    `files` is the modeled tree, keyed `(iid, path)`; `verification_specs` collects each
    grading `ProcessSpec`.
    """

    def __init__(self, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch) -> None:
        self.platform = platform
        self.files: dict[tuple[str, str], bytes] = {}
        self.dirs: set[tuple[str, str]] = set()
        self.verification_specs: list[ProcessSpec] = []
        original_exec, original_file, original_write = platform.exec_handler, platform.file, platform.write_file
        original_make_dir, original_paths = platform.make_dir, platform.paths

        def execute(iid: str, proc: ProcessSpec) -> ExecResult:
            if platform.spec_of(iid).labels.get(labels.ROLE) == labels.ROLE_STORAGE:
                return original_exec(iid, proc)
            return self._unit_exec(iid, proc)

        def file(iid: str, path: str) -> bytes | None:
            if (iid, path) in self.files:
                return self.files[iid, path]
            return original_file(iid, path)

        async def write(handle: InstanceHandle, path: str, data: bytes, **kwargs: Any) -> None:
            await original_write(handle, path, data, **kwargs)
            self.write(handle.iid, path, data)

        async def make_dir(handle: InstanceHandle, path: str, **kwargs: Any) -> None:
            await original_make_dir(handle, path, **kwargs)
            self.dirs.update((handle.iid, str(p)) for p in (Path(path), *Path(path).parents))

        def paths(iid: str) -> tuple[set[str], set[str]]:
            files, dirs = original_paths(iid)
            return (
                files | {path for owner, path in self.files if owner == iid},
                dirs | {path for owner, path in self.dirs if owner == iid},
            )

        platform.set_exec_handler(execute)
        monkeypatch.setattr(platform, "file", file)
        monkeypatch.setattr(platform, "write_file", write)
        monkeypatch.setattr(platform, "make_dir", make_dir)
        monkeypatch.setattr(platform, "paths", paths)

    def write(self, iid: str, path: str, data: bytes) -> None:
        """Place a file in one sandbox's modeled tree, as its own process would."""
        self.files[(iid, path)] = data
        self.dirs.update((iid, str(parent)) for parent in Path(path).parents)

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
            if argv[1] == "mkdir":
                for directory in map(Path, (arg for arg in argv[2:] if not arg.startswith("-"))):
                    self.dirs.update((iid, str(path)) for path in (directory, *directory.parents))
                return ExecResult(0, b"", b"")
            if argv[1] == "id":
                passwd = self.platform.file(iid, "/etc/passwd") or b"root:x:0:0::/:/bin/sh\n"
                for line in passwd.splitlines():
                    fields = line.split(b":")
                    if fields[0] == argv[3].encode():
                        return ExecResult(0, fields[2 if argv[2] == "-u" else 3] + b"\n", b"")
                return ExecResult(1, b"", b"unknown user")
            if argv[1] == "rm":
                self.files.pop((iid, argv[-1]), None)
                return ExecResult(0, b"", b"")
            if argv[1] in ("chmod", "chown", "sh", "true"):
                # chmod is the Harbor adapter preparing its log directories; chown is flotilla
                # giving a mounted volume its owner; sh -c covers the runtime's own start-up
                # bookkeeping; true is the liveness probe.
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


__all__ = ["VERIFY_COMMAND", "TaskHarness", "prepared_source", "write_task"]
