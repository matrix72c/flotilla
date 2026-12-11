"""Execute the public examples in the documentation and validate documentation links."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from flotilla.config import PlatformConfig
from flotilla.platform.base import ExecAttempt, ExecResult, InstanceHandle, ProcessSpec
from flotilla.testing.config import toml_file
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as deployment

ROOT = Path(__file__).resolve().parents[2]


def documented_example(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    document: str,
) -> None:
    """Real planning and a real run over the task the document shows; fake only the platform and registry."""
    cfg, platform, _tree = deployment
    text = (ROOT / document).read_text()
    task = tmp_path / "tasks" / "review-a-fix"
    # Each task file is the code block whose first line is a comment naming it.
    for name in ("task.toml", "environment/docker-compose.yaml", "tests/collect.py", "tests/verify.py"):
        [body] = re.findall(rf"```\w+\n# {re.escape(name)}\n(.*?)```", text, re.S)
        (task / name).parent.mkdir(parents=True, exist_ok=True)
        (task / name).write_text(body)
    for name in ("instructions/develop.md", "instructions/review.md", "skills/code-review/SKILL.md"):
        (task / name).parent.mkdir(parents=True, exist_ok=True)
        (task / name).write_text("Do the work.\n")
    # The examples load the platform from the file a site would ship; write the one they name.
    toml_file(cfg, tmp_path / "platform.toml")
    monkeypatch.chdir(tmp_path)

    original = platform.exec

    async def execute(handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None) -> ExecResult:
        if proc.argv[0] == "my-agent":
            await platform.write_file(handle, "/repo/REVIEW", b"approve\n", mode=0o644, uid=0, gid=0)
            return ExecResult(0, b"", b"")
        if proc.argv[0] == "make":
            return ExecResult(0, b"", b"")
        return await original(handle, proc, attempt=attempt)

    monkeypatch.setattr(platform, "exec", execute)


@pytest.mark.asyncio
@pytest.mark.parametrize("document", ["README.md", "README_zh.md"])
async def test_documented_example_runs(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    document: str,
) -> None:
    documented_example(deployment, tmp_path, monkeypatch, document)
    blocks = re.findall(r"```python\n(.*?)```", (ROOT / document).read_text(), re.S)
    [code] = [block for block in blocks if "async def main" in block]
    namespace: dict[str, Any] = {}
    exec(compile(code.replace("asyncio.run(main())", ""), document, "exec"), namespace)
    tree = deployment[2]
    before = tree.dirs | tree.files
    await namespace["main"]()
    verdict = json.loads((tmp_path / "runs/review-1/verdict.json").read_text())
    assert verdict["status"] == "scored", verdict
    assert verdict["rewards"] == {"fixed": 1}
    assert verdict["by_actor"] == {"developer": {"reward": 1}, "reviewer": {"reward": 1}}
    assert deployment[1].instances() == []
    # The shared volume stays under launches/<launch>/ until `flotilla gc` collects it; nothing else is left.
    left = (tree.dirs | tree.files) - before
    assert left and all(key == "launches" or key.startswith("launches/") for key in left), left


@pytest.mark.asyncio
async def test_integration_example(deployment: tuple[PlatformConfig, FakePlatform, SharedTree], tmp_path: Path) -> None:
    blocks = re.findall(r"```python\n(.*?)```", (ROOT / "REFERENCE.md").read_text(), re.S)
    [code] = [block for block in blocks if "def test_" in block]
    zh = re.findall(r"```python\n(.*?)```", (ROOT / "REFERENCE_zh.md").read_text(), re.S)
    [zh_code] = [block for block in zh if "def test_" in block]
    assert zh_code == code
    namespace: dict[str, object] = {}
    exec(compile(code, "REFERENCE.md", "exec"), namespace)
    [test] = [value for name, value in namespace.items() if name.startswith("test_")]
    await test(deployment, tmp_path)  # type: ignore[operator]


def test_local_documentation_links_resolve() -> None:
    paths = [
        ROOT / "README.md",
        ROOT / "README_zh.md",
        ROOT / "CONTRIBUTING.md",
        ROOT / "DESIGN.md",
        ROOT / "DESIGN_zh.md",
        ROOT / "REFERENCE.md",
        ROOT / "REFERENCE_zh.md",
    ]
    for path in paths:
        for link in re.findall(r"\]\(([^)]+)\)", path.read_text()):
            if "://" in link or link.startswith("#"):
                continue
            assert (path.parent / link.split("#")[0]).exists(), (path, link)
