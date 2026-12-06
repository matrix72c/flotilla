"""CPU command contracts and stage-aware deployment validation."""

from pathlib import Path

import pytest

from flotilla.cli import _build_parser
from flotilla.config import PlatformConfig
from flotilla.deployment import load_env_file
from flotilla.storage_build import StorageBuildOptions, StorageBuildResult
from flotilla.testing.config import config


def test_a_spec_touches_no_local_directory(tmp_path: Path) -> None:
    """Building a spec never reads a local directory: a config cache directory that does not exist still loads."""
    absent = tmp_path / "not-created"
    data = config().model_dump(mode="json")
    data["registry"] = {**data.get("registry", {}), "config_cache": str(absent)}
    cfg = PlatformConfig.from_mapping(data)
    assert cfg.registry.config_cache == absent


def test_env_is_literal_and_errors_never_echo_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_NATIVE_SECRET", raising=False)
    path = tmp_path / "prepare.env"
    path.write_text("export TEST_NATIVE_SECRET='literal $HOME $(id)'\n")
    load_env_file(path)
    import os

    assert os.environ["TEST_NATIVE_SECRET"] == "literal $HOME $(id)"
    path.write_text("TEST_NATIVE_SECRET='hidden secret\n")
    with pytest.raises(ValueError, match="line 1") as error:
        load_env_file(path)
    assert "hidden secret" not in str(error.value)


def test_legacy_prepare_is_not_silently_warmup() -> None:
    with pytest.raises(SystemExit):
        _build_parser().parse_args(["prepare", "task-key", "--config", "d.toml"])


def test_building_the_storage_image_does_not_publish_unless_asked() -> None:
    """A local build is not a deployable pin: only a remote digest is, and `push` is opt-in."""
    options = StorageBuildOptions(image="reg/storage:v1")
    assert not options.push
    local = StorageBuildResult(image="reg/storage:v1", image_id="sha256:test", remote_digest=None, published_image=None)
    assert local.pin is None
