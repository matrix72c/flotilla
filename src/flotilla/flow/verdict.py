"""The one result of a run, written as `verdict.json`."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from flotilla.flow.harness import ActorReport
from flotilla.verifier import Infra, Result

Status = Literal["scored", "infra", "invalid"]
Phase = Literal["environment", "setup", "actors", "collect", "verify"]
#: Whose code failed: the task's own definition, scripts and tests; a harness; the platform; the flow itself.
Origin = Literal["task", "harness", "platform", "flow"]


@dataclass(frozen=True)
class Verdict:
    """`rewards`, `by_actor` and `evidence` only when scored; `phase`, `origin`, `reason` only when not."""

    status: Status
    task_hash: str
    actors: Mapping[str, ActorReport] = field(default_factory=dict)
    rewards: Mapping[str, float] | None = None
    by_actor: Mapping[str, Mapping[str, float]] | None = None
    evidence: Any = None
    phase: Phase | None = None
    origin: Origin | None = None
    reason: str | None = None
    retryable: bool | None = None  # infra only
    config: Mapping[str, Any] | None = None  # the run config's `task.toml`-shaped table
    timeout_multiplier: float | None = None
    #: How long each script phase that ran took, in seconds: `setup`, `collect`, `verify`, a failed one included.
    durations: Mapping[str, float] = field(default_factory=dict)

    def write(self, path: Path) -> None:
        if self.status == "scored":
            if self.rewards is None or any(
                v is not None for v in (self.phase, self.origin, self.reason, self.retryable)
            ):
                raise ValueError("scored verdict requires rewards and no failure fields")
            try:
                Result(self.rewards, self.by_actor, self.evidence)
            except Infra as exc:
                raise ValueError(exc.reason) from exc
            if self.by_actor is not None and not self.by_actor.keys() <= self.actors.keys():
                raise ValueError("by_actor references an unreported actor")
        else:
            if any(v is not None for v in (self.rewards, self.by_actor, self.evidence)):
                raise ValueError("unscored verdict cannot carry grading results")
            if self.phase is None or self.origin is None or not self.reason:
                raise ValueError("unscored verdict requires phase, origin and reason")
            if (self.status == "infra") != (self.retryable is not None):
                raise ValueError("only infra verdicts carry a retry decision")
        record = {k: v for k, v in asdict(self).items() if v is not None}
        path.write_text(json.dumps(record, indent=2, sort_keys=True, allow_nan=False) + "\n")
