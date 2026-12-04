import json
from pathlib import Path

import pytest

from flotilla.flow.harness import ActorReport
from flotilla.flow.verdict import Verdict


def test_infra_before_first_actor_has_no_score(tmp_path: Path) -> None:
    path = tmp_path / "verdict.json"
    Verdict("infra", "hash", phase="environment", reason="unavailable", retryable=True).write(path)
    assert json.loads(path.read_bytes()) == {
        "actors": {},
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
