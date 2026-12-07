"""Open prepared fixture environments for public lifecycle contracts."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from flotilla import Environment, Flotilla, OpenOptions
from flotilla.models.plan import TrialPlan


@dataclass
class FixtureRequest:
    task: TrialPlan
    request_id: str
    timeout: float | None = None
    exec_env: dict[str, dict[str, str]] = field(default_factory=dict)


def options(request: FixtureRequest) -> OpenOptions:
    return OpenOptions(
        request_id=request.request_id,
        startup_timeout=request.timeout,
        lifetime=request.timeout,
        exec_env=request.exec_env,
    )


async def open_fixture(fleet: Flotilla, request: FixtureRequest) -> Environment:
    return await fleet.open(request.task, options(request))


@asynccontextmanager
async def environment(fleet: Flotilla, request: FixtureRequest) -> AsyncIterator[Environment]:
    async with fleet.environment(request.task, options(request)) as env:
        yield env
