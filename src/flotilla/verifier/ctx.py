"""The `ctx` that `setup`, `collect` and `verify` receive (design 4.5).

One class for all three; what a phase may call is the table in 4.5, and calling the rest
raises `RuntimeError`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Mapping, Sequence
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any, Literal

from harbor.models.trial.artifact_manifest import ArtifactManifestEntry
from pydantic import TypeAdapter, ValidationError

from flotilla.compose.paths import confined
from flotilla.models.platform import ExecResult, FlotillaError
from flotilla.models.task import EnvironmentMode
from flotilla.platform.sandbox_root import BUSYBOX
from flotilla.runtime.environment import Environment, Service
from flotilla.verifier import Infra, Result

_MANIFEST = TypeAdapter(list[ArtifactManifestEntry])

Phase = Literal["setup", "collect", "verify"]


def read_manifest(artifacts: Path) -> list[ArtifactManifestEntry]:
    path = artifacts / "manifest.json"
    try:
        if path.is_symlink() or not path.is_file():
            raise Infra("cannot read artifacts/manifest.json")
        return _MANIFEST.validate_json(path.read_bytes())
    except (OSError, ValidationError) as exc:
        raise Infra("cannot read artifacts/manifest.json") from exc


class UnknownService(LookupError):
    """The script named a service or an Actor the task does not define: a task error, found at runtime."""


async def _observe[T](operation: Awaitable[T]) -> T:
    try:
        return await operation
    except (FlotillaError, OSError) as exc:
        raise Infra(str(exc), retryable=True) from exc


class ServiceContext:
    def __init__(self, ctx: Context, name: str, service: Service) -> None:
        self._ctx = ctx
        self.name = name
        self._service = service
        self._users: dict[str, tuple[int, int]] = {}
        self._user_lock = asyncio.Lock()

    async def _identity(self, user: str | None) -> tuple[int | None, int | None]:
        if user is None:
            return None, None
        uid, _, gid = user.partition(":")
        if uid.isdecimal() and gid.isdecimal():
            return int(uid), int(gid)
        async with self._user_lock:
            if user not in self._users:
                values = []
                for flag in ("-u", "-g"):
                    result = await _observe(
                        self._service.exec([BUSYBOX, "id", flag, user], timeout=self._ctx._remaining())
                    )
                    if result.timed_out:
                        raise Infra(f"identity lookup timed out for {user!r} on {self.name}", retryable=True)
                    value = result.stdout.strip()
                    if result.exit_code or not value.isdigit():
                        raise ValueError(f"cannot resolve execution identity {user!r} on {self.name}")
                    values.append(int(value))
                self._users[user] = values[0], values[1]
            return self._users[user]

    async def _test(self, predicate: str, source: str) -> bool:
        result = await _observe(self._service.exec([BUSYBOX, "test", predicate, source]))
        if result.timed_out or result.exit_code not in (0, 1) or result.stderr:
            raise Infra(f"cannot inspect evidence on {self.name}: {source}", retryable=True)
        return result.exit_code == 0

    async def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float | None = None,
        user: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        """Run in this service; `user`/`env` default to `[verifier]`'s, `timeout` to the phase's remaining time."""
        uid, gid = await self._identity(self._ctx._user if user is None else user)
        return await _observe(
            self._service.exec(
                argv,
                timeout=self._ctx._remaining() if timeout is None else timeout,
                uid=uid,
                gid=gid,
                env={**self._ctx._env, **(env or {})},
            )
        )

    async def read_file(self, path: str) -> bytes:
        return await self._service.read_file(path)

    async def write_file(self, path: str, data: bytes, *, mode: int = 0o644) -> None:
        await self._service.write_file(path, data, mode=mode)

    async def upload_dir(self, source: Path, target: str) -> None:
        await self._service.upload_dir(source, target)

    async def save(self, source: str, name: str, *, exclude: Sequence[str] = ()) -> Path | None:
        """collect: store a file or directory as `artifacts/<name>` and append its manifest entry.

        Absent: entry `failed`, returns None. Present but unreadable, or the channel failed: raises.
        """
        ctx = self._ctx
        if ctx._phase != "collect":
            raise RuntimeError("save is only available in collect")
        relative = Path(name)
        target = confined(ctx._artifacts, name)
        if not relative.parts or relative.parts[0] == "manifest.json" or ".." in relative.parts:
            raise ValueError(f"invalid evidence name: {name!r}")
        if target != ctx._artifacts / relative:
            raise ValueError(f"evidence destination is a symlink: {name!r}")
        destination = (Path("artifacts") / relative).as_posix()
        async with ctx._collect_lock:
            kind: Literal["file", "directory"] = "file"
            status: Literal["ok", "empty", "failed", "skipped"]
            for prior in ctx._entries:
                if prior.status not in ("ok", "empty"):
                    continue
                if prior.destination == destination:
                    kind, status = prior.type, "skipped"
                    break
                saved = Path(prior.destination)
                if saved.is_relative_to(destination) or Path(destination).is_relative_to(saved):
                    raise ValueError(f"overlapping evidence destination: {name!r}")
            else:
                if not await self._test("-e", source):
                    status = "failed"
                else:
                    if target.exists():
                        raise ValueError(f"evidence destination already exists: {name!r}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if await self._test("-d", source):
                        kind = "directory"
                        await _observe(self._service.download_dir(source, target, exclude=exclude))
                        status = "ok" if any(target.iterdir()) else "empty"
                    else:
                        await _observe(self._service.download_file(source, target))
                        status = "ok"
            entry = ArtifactManifestEntry(
                source=source,
                destination=destination,
                type=kind,
                status=status,
                service=self.name,
                exclude=list(exclude) if kind == "directory" else [],
            )
            ctx._entries.append(entry)
            ctx._write_manifest()
            return None if status == "failed" else target

    async def stop(self) -> None:
        if self._ctx._phase != "collect" or self._ctx.environment_mode != "separate":
            raise RuntimeError("stop is only available in separate collect")
        await self._service.terminate()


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
        self._phase = phase
        self.environment_mode = mode
        self._artifacts = confined(artifacts.parent, artifacts.name)
        self._environment = environment
        self._actors = actors
        self._user = user
        self._env = env
        self._deadline = deadline
        self._services: dict[str, ServiceContext] = {}
        if phase == "collect":
            self._collect_lock = asyncio.Lock()
            self._artifacts.mkdir(parents=True, exist_ok=True)
            self._entries: list[ArtifactManifestEntry] = []
            if (self._artifacts / "manifest.json").exists():
                self._entries = read_manifest(self._artifacts)
            else:
                self._write_manifest()

    def _write_manifest(self) -> None:
        with TemporaryDirectory(dir=self._artifacts) as scratch:
            path = Path(scratch) / "manifest.json"
            path.write_bytes(_MANIFEST.dump_json(self._entries, indent=2) + b"\n")
            path.replace(self._artifacts / "manifest.json")

    @cached_property
    def _saved(self) -> dict[str, ArtifactManifestEntry]:
        return {entry.destination: entry for entry in read_manifest(self._artifacts) if entry.status in ("ok", "empty")}

    def _remaining(self) -> float:
        remaining = self._deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError(f"{self._phase} deadline exceeded")
        return remaining

    def service(self, name: str) -> ServiceContext:
        if name not in self._services:
            try:
                service = self._environment.service(name)
            except KeyError:
                raise UnknownService(f"{self._phase}: the task has no service {name!r}") from None
            self._services[name] = ServiceContext(self, name, service)
        return self._services[name]

    def actor(self, name: str) -> ServiceContext:
        if self._phase != "collect":
            raise RuntimeError("actor is only available in collect")
        if name not in self._actors:
            raise UnknownService(f"collect: the task has no Actor {name!r}")
        return self.service(self._actors[name])

    def artifact(self, name: str) -> Path | None:
        """verify: `artifacts/<name>` if it was saved, else None."""
        if self._phase != "verify":
            raise RuntimeError("artifact is only available in verify")
        path = confined(self._artifacts, name)
        entry = self._saved.get((Path("artifacts") / name).as_posix())
        if entry is None:
            return None
        if path != self._artifacts / name:
            raise Infra(f"saved artifact path was redirected: {name}")
        if not (path.is_file() if entry.type == "file" else path.is_dir()):
            raise Infra(f"saved artifact is missing or has the wrong type: {name}")
        return path

    def result(
        self,
        rewards: Mapping[str, float],
        by_actor: Mapping[str, Mapping[str, float]] | None = None,
        evidence: Any = None,
    ) -> Result:
        if self._phase != "verify":
            raise RuntimeError("result is only available in verify")
        return Result(rewards, by_actor, evidence)
