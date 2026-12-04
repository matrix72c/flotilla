"""The one result of a run, written as `verdict.json`."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from flotilla.flow.harness import ActorReport

Status = Literal["scored", "infra", "invalid"]
Phase = Literal["environment", "setup", "actors", "collect", "verify"]


@dataclass(frozen=True)
class Verdict:
    """`rewards`, `by_actor` and `evidence` only when scored; `phase`, `reason` only when not."""

    status: Status
    task_hash: str
    actors: Mapping[str, ActorReport] = field(default_factory=dict)
    rewards: Mapping[str, float] | None = None
    by_actor: Mapping[str, Mapping[str, float]] | None = None
    evidence: Any = None
    phase: Phase | None = None
    reason: str | None = None
    retryable: bool | None = None  # infra only
    overrides: Mapping[str, Any] = field(default_factory=dict)
    timeout_multiplier: float | None = None

    def write(self, path: Path) -> None:
        record = {k: v for k, v in asdict(self).items() if v is not None}
        if not self.overrides:
            del record["overrides"]
        path.write_text(json.dumps(record, indent=2, sort_keys=True, allow_nan=False) + "\n")
