"""What `setup.py`, `collect.py` and `verify.py` import: the result type and the infra signal."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


class Infra(Exception):
    """This run cannot be graded: no score, not a zero."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Result:
    rewards: Mapping[str, float]
    by_actor: Mapping[str, Mapping[str, float]] | None = None
    evidence: Any = None


__all__ = ["Infra", "Result"]
