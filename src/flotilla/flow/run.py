"""The nine steps of design 2.3 over one task."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from flotilla.deployment import Deployment
from flotilla.flow.harness import Harness
from flotilla.flow.verdict import Verdict
from flotilla.runtime.client import Flotilla


@dataclass(frozen=True)
class RunConfig:
    """Design 2.2, with the harness bindings already resolved to one harness per Actor."""

    task: Path
    run_id: str
    output_dir: Path
    harnesses: Mapping[str, Harness]  # Actor name -> harness; keys are exactly the task's Actors
    params: Mapping[str, str] = field(default_factory=dict)
    resources: Mapping[str, Mapping[str, str]] = field(default_factory=dict)  # service -> cpus/memory
    overrides: Mapping[str, Any] = field(default_factory=dict)
    timeout_multiplier: float | None = None


async def run(deployment: Deployment, fleet: Flotilla, config: RunConfig) -> Verdict:
    """Plan, run and grade the task; write `verdict.json` and return it.

    A planning error raises before anything is created and writes nothing. Cancellation cleans
    up and writes nothing.
    """
    raise NotImplementedError
