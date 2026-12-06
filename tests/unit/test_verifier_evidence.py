import json
from collections.abc import Callable, Iterator
from pathlib import Path
from time import monotonic
from typing import Any
from unittest.mock import Mock

import pytest

from flotilla.runtime.environment import Environment
from flotilla.verifier import Infra, Result
from flotilla.verifier.ctx import Context, Phase

MakeContext = Callable[[Path, Phase], Context]


@pytest.fixture
def make_context() -> Iterator[MakeContext]:
    environment = Mock(spec_set=Environment)

    def make(artifacts: Path, phase: Phase) -> Context:
        return Context(
            phase,
            environment,
            mode="shared",
            actors={"picker": "packing-desk"},
            user=None,
            env={},
            artifacts=artifacts,
            deadline=monotonic() + 60,
        )

    yield make
    assert not environment.mock_calls


def entry(name: str, status: str, kind: str = "file") -> dict[str, object]:
    return {
        "source": f"/warehouse/{name}",
        "destination": f"artifacts/{name}",
        "type": kind,
        "status": status,
        "service": "packing-desk",
        "exclude": [],
    }


def manifest(root: Path, *entries: dict[str, object]) -> None:
    (root / "manifest.json").write_text(json.dumps(entries))


def test_artifact_uses_evidence_names_relative_to_root(tmp_path: Path, make_context: MakeContext) -> None:
    receipt = tmp_path / "receipt.json"
    receipt.write_text("first receipt")
    nested = tmp_path / "artifacts/receipt.json"
    nested.parent.mkdir()
    nested.write_text("second receipt")
    returns = tmp_path / "returns"
    returns.mkdir()
    manifest(
        tmp_path,
        entry("receipt.json", "ok"),
        entry("receipt.json", "skipped"),
        entry("artifacts/receipt.json", "ok"),
        entry("returns", "empty", "directory"),
    )

    ctx = make_context(tmp_path, "verify")
    assert ctx.artifact("receipt.json") == receipt
    assert ctx.artifact("artifacts/receipt.json") == nested
    assert ctx.artifact("returns") == returns


def test_existing_files_without_successful_entries_are_not_evidence(tmp_path: Path, make_context: MakeContext) -> None:
    (tmp_path / "label").touch()
    (tmp_path / "invoice").touch()
    manifest(tmp_path, entry("label", "failed"))

    ctx = make_context(tmp_path, "verify")
    assert ctx.artifact("label") is None
    assert ctx.artifact("invoice") is None


@pytest.mark.parametrize("phase", ["setup", "collect"])
def test_artifact_and_result_are_verify_only(tmp_path: Path, make_context: MakeContext, phase: Phase) -> None:
    manifest(tmp_path)
    ctx = make_context(tmp_path, phase)
    with pytest.raises(RuntimeError):
        ctx.artifact("receipt.json")
    with pytest.raises(RuntimeError):
        ctx.result({"packed": 1.0})


def test_result_preserves_actor_scores_and_evidence(tmp_path: Path, make_context: MakeContext) -> None:
    manifest(tmp_path)
    ctx = make_context(tmp_path, "verify")
    rewards = {"dispatched": 0.0}
    by_actor = {"picker": {"packed": 1.0}}
    evidence = {"order": "W-17", "missing": ["label"]}
    assert ctx.result(rewards, by_actor=by_actor, evidence=evidence) == Result(rewards, by_actor, evidence)


@pytest.mark.parametrize("value", [True, "0", float("nan"), float("inf")])
def test_script_cannot_return_an_invalid_score(value: Any) -> None:
    with pytest.raises(Infra):
        Result({"packed": value})
    with pytest.raises(Infra):
        Result({"reward": 0}, {"picker": {"packed": value}})


def test_script_cannot_return_non_json_evidence() -> None:
    with pytest.raises(Infra):
        Result({"reward": 0}, evidence={"receipt": b"unparsed"})


def test_artifact_refuses_parent_traversal(tmp_path: Path, make_context: MakeContext) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    (tmp_path / "inventory").touch()
    manifest(root)
    ctx = make_context(root, "verify")
    with pytest.raises(ValueError):
        ctx.artifact("../inventory")


def test_artifact_refuses_symlink_escape(tmp_path: Path, make_context: MakeContext) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    (tmp_path / "inventory").touch()
    (root / "shelf").symlink_to(tmp_path, target_is_directory=True)
    manifest(root, entry("shelf/inventory", "ok"))
    with pytest.raises(ValueError):
        make_context(root, "verify").artifact("shelf/inventory")


@pytest.mark.parametrize("link_parent", [False, True], ids=["file", "parent"])
def test_redirected_saved_artifact_is_infra(tmp_path: Path, make_context: MakeContext, link_parent: bool) -> None:
    original = tmp_path / "packed/receipt"
    other = tmp_path / "released/receipt"
    other.parent.mkdir()
    other.write_text("other receipt")
    if link_parent:
        original.parent.symlink_to(other.parent, target_is_directory=True)
    else:
        original.parent.mkdir()
        original.symlink_to(other)
    manifest(tmp_path, entry("packed/receipt", "ok"), entry("released/receipt", "ok"))
    ctx = make_context(tmp_path, "verify")
    with pytest.raises(Infra, match="redirected"):
        ctx.artifact("packed/receipt")
    assert ctx.artifact("released/receipt") == other


def test_lost_saved_artifact_is_infra(tmp_path: Path, make_context: MakeContext) -> None:
    manifest(tmp_path, entry("packing-list", "ok"))
    with pytest.raises(Infra):
        make_context(tmp_path, "verify").artifact("packing-list")


@pytest.mark.parametrize("contents", ["[", "{}"], ids=["invalid-json", "not-an-entry-list"])
def test_corrupt_manifest_is_infra(tmp_path: Path, make_context: MakeContext, contents: str) -> None:
    (tmp_path / "manifest.json").write_text(contents)
    with pytest.raises(Infra):
        make_context(tmp_path, "verify").artifact("packing-list")
