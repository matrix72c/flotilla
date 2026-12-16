"""Command-line parsing and dispatch of `flotilla gc` and `flotilla validate`.

Only argument parsing and dispatch are tested here; the platform behavior is in `test_gc.py`.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from flotilla.cli import main
from flotilla.config import PlatformConfig
from flotilla.testing.config import toml_file
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree


def _deployment(tmp_path: Path, **extra: Any) -> Path:
    """A minimal working platform file, named the way `flotilla gc` takes one."""
    return toml_file(
        PlatformConfig.from_mapping(
            {
                "opensandbox": {
                    "endpoint": "http://os.test",
                    "credential_env": "FLOTILLA_CRED",
                    "network": {"sandbox_cidrs": ["10.0.0.0/16"], "platform_cidrs": ["169.254.169.254/32"]},
                },
                "storage": {
                    "volumes": "host",
                    "host_path": "/srv/flotilla",
                    "sandbox": {"image": "reg/flotilla@sha256:" + "a" * 64},
                },
                **extra,
            }
        ),
        tmp_path / "platform.toml",
    )


# ───────────────────────────── Argument parsing ─────────────────────────────


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["gc"], id="gc-missing-deployment"),
        pytest.param(["validate"], id="validate-missing-deployment"),
    ],
)
def test_missing_arguments_exit_2(argv: list[str]) -> None:
    """argparse raises `SystemExit(2)` on a missing required argument instead of returning 2; assert the exception."""
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "options",
    [
        ["--param", "missing-equals"],
        ["--concurrency", "0"],
        ["--default-network", "open"],
        ["--repeat", "1"],
        ["--startup", "5"],
        ["--runtime", "--concurrency", "0"],
        ["--runtime", "--repeat", "-1"],
        ["--runtime", "--startup", "0"],
    ],
)
def test_validate_rejects_invalid_options(options: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["validate", "task", "--config", "platform.toml", *options])
    assert exc.value.code == 2


def test_only_two_commands_exist() -> None:
    """Everything a deployment needs from outside its own process, and nothing a caller can do in it."""
    from flotilla.cli import _build_parser

    [subparsers] = [a for a in _build_parser()._actions if isinstance(a, argparse._SubParsersAction)]
    assert sorted(subparsers.choices) == ["gc", "validate"]


# ───────────────────────────── gc dispatch ─────────────────────────────


def test_gc_of_an_unreadable_config_exits_2(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """A file that does not exist is a config error (exit code 2), not a traceback."""
    assert main(["gc", "--config", str(tmp_path / "absent.toml"), "--launch", "L9"]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_parser_exposes_gc_flags() -> None:
    from flotilla.cli import _build_parser

    parser = _build_parser()
    gc = parser.parse_args(["gc", "--config", "platform.toml", "--launch", "L1"])
    assert gc.launch == "L1" and gc.command == "gc"


@pytest.mark.asyncio
async def test_gc_without_a_storage_sandbox_deletes_sandboxes_and_leaves_directories(
    tmp_path: Path,
    platform: FakePlatform,
    clock: ManualClock,
    tree: SharedTree,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from flotilla import cli
    from flotilla.core import labels
    from flotilla.platform.base import ErrorCategory, ExternalPolicy, FlotillaError, InstanceSpec, Resources

    tree.dirs.update({"launches", "launches/L0"})
    spec = InstanceSpec(
        image="svc@sha256:abc",
        entrypoint=("sleep",),
        labels={labels.LAUNCH: "L0", labels.TRIAL: "t1", labels.UNIT: "web", labels.ROLE: labels.ROLE_UNIT},
        timeout_seconds=3600,
        resources=Resources(cpu="1", memory="2Gi"),
        mounts=(),
        external=ExternalPolicy(mode="none"),
    )
    orphan = (await platform.create(spec)).iid
    # The storage sandbox image cannot be pulled: its create is rejected.
    platform.inject_fault("create", FlotillaError("image pull failed", category=ErrorCategory.IMAGE, retryable=False))
    monkeypatch.setattr(cli, "SystemClock", lambda: clock)
    monkeypatch.setattr(PlatformConfig, "build_platform", lambda *_, **__: platform)
    monkeypatch.setattr(platform, "aclose", AsyncMock(), raising=False)
    args = cli._build_parser().parse_args(["gc", "--config", str(_deployment(tmp_path)), "--launch", "L0"])
    assert await clock.run(cli._gc(args)) == 1  # directories could not be collected
    captured = capsys.readouterr()
    assert "storage sandbox unavailable" in captured.err and "directory left" in captured.out
    assert orphan not in platform.iids()
    assert "launches/L0" in tree.dirs
