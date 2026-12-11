import json
from pathlib import Path

import pytest

from flotilla.flow.harness import ActorReport
from flotilla.flow.verdict import Verdict


def test_infra_before_first_actor_has_no_score(tmp_path: Path) -> None:
    path = tmp_path / "verdict.json"
    Verdict("infra", "hash", phase="environment", origin="platform", reason="unavailable", retryable=True).write(path)
    assert json.loads(path.read_bytes()) == {
        "actors": {},
        "durations": {},
        "origin": "platform",
        "phase": "environment",
        "reason": "unavailable",
        "retryable": True,
        "status": "infra",
        "task_hash": "hash",
    }


def test_zero_score_and_empty_evidence_are_not_absent(tmp_path: Path) -> None:
    path = tmp_path / "verdict.json"
    Verdict("scored", "hash", {"picker": ActorReport("completed", 2)}, {"packed": 0}, evidence={}).write(path)
    assert json.loads(path.read_bytes()) == {
        "actors": {"picker": {"reason": "completed", "duration_sec": 2}},
        "durations": {},
        "evidence": {},
        "rewards": {"packed": 0},
        "status": "scored",
        "task_hash": "hash",
    }


def test_nonfinite_score_is_not_published(tmp_path: Path) -> None:
    path = tmp_path / "verdict.json"
    with pytest.raises(ValueError):
        Verdict("scored", "hash", rewards={"packed": float("nan")}).write(path)
    assert not path.exists()


@pytest.mark.parametrize(
    "verdict",
    [
        Verdict("infra", "h", rewards={"reward": 0}, phase="verify", origin="platform", reason="lost", retryable=True),
        Verdict("infra", "h", phase="setup", reason="timeout"),
        Verdict("invalid", "h", phase="verify", reason="wrong signature", retryable=False),
        Verdict("invalid", "h", reason="unknown service"),
        Verdict("invalid", "h", phase="verify", reason="wrong signature"),
        Verdict("scored", "h", rewards={"reward": 1}, origin="task"),
        Verdict("scored", "h"),
        Verdict("scored", "h", rewards={"reward": 1}, reason="lost"),
        Verdict("scored", "h", rewards={"reward": 1}, by_actor={"unknown": {"reward": 1}}),
    ],
)
def test_inconsistent_verdict_leaves_previous_result_untouched(tmp_path: Path, verdict: Verdict) -> None:
    path = tmp_path / "verdict.json"
    path.write_bytes(b"previous result")
    with pytest.raises(ValueError):
        verdict.write(path)
    assert path.read_bytes() == b"previous result"


def test_invalid_verdict_records_explicit_empty_config(tmp_path: Path) -> None:
    path = tmp_path / "verdict.json"
    Verdict("invalid", "h", phase="setup", origin="task", reason="unknown service", config={}).write(path)
    assert json.loads(path.read_bytes()) == {
        "status": "invalid",
        "task_hash": "h",
        "actors": {},
        "durations": {},
        "origin": "task",
        "phase": "setup",
        "reason": "unknown service",
        "config": {},
    }


def test_config_is_written_only_when_the_run_sets_it(tmp_path: Path) -> None:
    path = tmp_path / "verdict.json"
    config = {"verifier": {"setup_timeout_sec": 60}}
    Verdict("scored", "h", rewards={"reward": 1}, config=config).write(path)
    assert json.loads(path.read_bytes())["config"] == config
    Verdict("scored", "h", rewards={"reward": 1}).write(path)
    assert "config" not in json.loads(path.read_bytes())
