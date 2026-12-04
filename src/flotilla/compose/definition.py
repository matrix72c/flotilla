"""Read a task directory into a `TaskDefinition` (design 4.1, 4.2, 4.6)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from flotilla.models.task import TaskDefinition


def load_definition(
    path: Path,
    *,
    params: Mapping[str, str],
    overrides: Mapping[str, Any] | None = None,
    timeout_multiplier: float | None = None,
) -> TaskDefinition:
    """Read, normalize the Harbor form, merge overrides, apply the multiplier, check.

    Raises `TaskError` for every planning error of design 4.2 that needs only the task and the
    parameters (harness and platform checks are the caller's).
    """
    raise NotImplementedError


def substitute(value: str, params: Mapping[str, str]) -> str:
    """`${VAR}` and `${VAR:-default}` from `params`; a missing variable without a default raises KeyError."""
    raise NotImplementedError
