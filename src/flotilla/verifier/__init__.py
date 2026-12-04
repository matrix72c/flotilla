"""What `setup.py`, `collect.py` and `verify.py` import: the result type and the infra signal."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


class Infra(Exception):
    """This run cannot be graded: no score, not a zero.

    `retryable` is True when the platform failed and the same task may simply be run again: a
    command channel that failed or timed out. It is False when the task's own scripts raised or
    produced a result that cannot be graded; running the same thing again fails the same way.
    """

    def __init__(self, reason: str, *, retryable: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


@dataclass(frozen=True)
class Result:
    rewards: Mapping[str, float]
    by_actor: Mapping[str, Mapping[str, float]] | None = None
    evidence: Any = None

    def __post_init__(self) -> None:
        _check_scores(self.rewards)
        if self.by_actor is not None:
            if not isinstance(self.by_actor, Mapping) or not all(isinstance(k, str) for k in self.by_actor):
                raise Infra("by_actor must map actor names to rewards")
            for scores in self.by_actor.values():
                _check_scores(scores)
        if self.evidence is not None:
            try:
                json.dumps(self.evidence, allow_nan=False)
            except (ValueError, TypeError) as exc:
                raise Infra("evidence must be a JSON value") from exc


def _check_scores(scores: Mapping[str, float]) -> None:
    if not isinstance(scores, Mapping) or not all(
        isinstance(name, str) and (type(v) is int or (type(v) is float and math.isfinite(v)))
        for name, v in scores.items()
    ):
        raise Infra("rewards must map names to finite numbers")


__all__ = ["Infra", "Result"]
