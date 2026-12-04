"""The `ctx` that `setup`, `collect` and `verify` receive (design 4.5).

One class for all three; what a phase may call is the table in 4.5, and calling the rest
raises `RuntimeError`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from flotilla.models.platform import ExecResult
from flotilla.models.task import EnvironmentMode
from flotilla.runtime.environment import Environment
from flotilla.verifier import Result

Phase = Literal["setup", "collect", "verify"]


class ServiceContext:
    name: str

    async def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float | None = None,
        user: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        """Run in this service; `user`/`env` default to `[verifier]`'s, `timeout` to the phase's remaining time."""
        raise NotImplementedError

    async def read_file(self, path: str) -> bytes:
        raise NotImplementedError

    async def write_file(self, path: str, data: bytes, *, mode: int = 0o644) -> None:
        raise NotImplementedError

    async def upload_dir(self, source: Path, target: str) -> None:
        raise NotImplementedError

    async def save(self, source: str, name: str, *, exclude: Sequence[str] = ()) -> Path | None:
        """collect: store a file or directory as `artifacts/<name>` and append its manifest entry.

        Absent: entry `failed`, returns None. Present but unreadable, or the channel failed: raises.
        """
        raise NotImplementedError

    async def stop(self) -> None:
        """collect, separate only: delete this service's sandbox (`Service.terminate`)."""
        raise NotImplementedError


class Context:
    def __init__(
        self,
        phase: Phase,
        environment: Environment,
        *,
        mode: EnvironmentMode,
        actors: Mapping[str, str],  # Actor name -> service
        user: str | None,  # [verifier].user
        env: Mapping[str, str],  # [verifier].env, placeholders substituted
        artifacts: Path,  # <out>/artifacts
        deadline: float,  # time.monotonic() at which the phase's timeout ends
    ) -> None:
        raise NotImplementedError

    environment_mode: EnvironmentMode

    def service(self, name: str) -> ServiceContext:
        raise NotImplementedError

    def actor(self, name: str) -> ServiceContext:
        """collect: the service the Actor ran in."""
        raise NotImplementedError

    def artifact(self, name: str) -> Path | None:
        """verify: `artifacts/<name>` if it was saved, else None."""
        raise NotImplementedError

    def result(
        self,
        rewards: Mapping[str, float],
        by_actor: Mapping[str, Mapping[str, float]] | None = None,
        evidence: Any = None,
    ) -> Result:
        raise NotImplementedError
