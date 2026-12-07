"""Execute the public examples in the documentation and validate documentation links."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from flotilla.config import PlatformConfig
from flotilla.platform.base import ExecAttempt, ExecResult, InstanceHandle, ProcessSpec
from flotilla.testing.config import toml_file
from flotilla.testing.planning import APP
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as deployment

ROOT = Path(__file__).resolve().parents[2]


def documented_example(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real planning and a real run over a real task directory; fake only the platform and registry."""
    cfg, platform, _tree = deployment
    task = tmp_path / "tasks" / "demo" / "redis"
    (task / "environment").mkdir(parents=True)
    (task / "instruction.md").write_text("Check connectivity.\n")
    (task / "tests").mkdir()
    (task / "tests/test.sh").write_text("#!/bin/sh\nexit 0\n")
    (task / "task.toml").write_text(f'[environment]\ndocker_image = "{APP}"\n')
    (task / "environment/docker-compose.yaml").write_text(
        f'services:\n  main: {{}}\n  cache:\n    image: {APP}\n    command: ["/bin/true"]\n'
    )
    # The examples load the platform from the file a site would ship; write the one they name.
    toml_file(cfg, tmp_path / "platform.toml")
    monkeypatch.chdir(tmp_path)

    original = platform.exec

    async def execute(handle: InstanceHandle, proc: ProcessSpec, *, attempt: ExecAttempt | None = None) -> ExecResult:
        if proc.argv[0] == "redis-cli":
            return ExecResult(0, b"PONG\n", b"")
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
    documented_example(deployment, tmp_path, monkeypatch)
    blocks = re.findall(r"```python\n(.*?)```", (ROOT / document).read_text(), re.S)
    [code] = [block for block in blocks if "async def main" in block]
    namespace: dict[str, Any] = {}
    exec(compile(code.replace("asyncio.run(main())", ""), document, "exec"), namespace)
    await namespace["main"]()
    assert deployment[1].instances() == []
    assert not any(key.startswith("launches/") for key in deployment[2].dirs | deployment[2].files)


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
