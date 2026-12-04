"""The built-ins for a task without `collect.py` or `verify.py`: Harbor's own code (design 4.5).

Both borrow the open environment as a Harbor environment (`FlotillaEnvironment.view`) and
call Harbor 0.26's `ArtifactHandler` and `Verifier` on it.
"""

from __future__ import annotations

from pathlib import Path

from flotilla.config import PlatformConfig
from flotilla.models.task import TaskDefinition
from flotilla.runtime.environment import Environment
from flotilla.verifier import Result


async def harbor_collect(
    definition: TaskDefinition, environment: Environment, out: Path, *, config: PlatformConfig
) -> None:
    """Collect hooks and artifacts into `<out>/artifacts`, Actor services first.

    In `separate` mode the Actor services are terminated before the other services' hooks and
    artifacts, as Harbor stops `main` before its sidecars.
    """
    raise NotImplementedError


async def harbor_verify(
    definition: TaskDefinition, environment: Environment, out: Path, *, config: PlatformConfig, timeout: float
) -> Result:
    """Harbor's `test.sh` in `environment`'s `main`; in `separate` mode put the `ok` artifacts back first."""
    raise NotImplementedError
