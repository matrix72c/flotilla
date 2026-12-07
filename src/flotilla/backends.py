"""Sandbox backend settings and the shape of a backend.

A backend is registered by adding it to `BACKENDS` in `flotilla.config` -- that table is the whole
discovery mechanism. The built-in OpenSandbox backend is configured by `[opensandbox]`; another
backend is selected with `backend = "<name>"` plus a `[backends.<name>]` table, validated by its
`settings_model`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from flotilla.platform.base import Capabilities, Clock, Platform

if TYPE_CHECKING:
    # Modules, not packages: importing this file must not pull the Compose parser in at runtime.
    from flotilla.compose.plan_task import ImageConfigSource
    from flotilla.config import PlatformConfig

BUILTIN = "opensandbox"
_NAME = re.compile(r"[a-z][a-z0-9_-]*")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class CreatePacing(BaseModel):
    """How often and how many at once a backend sends a create request."""

    model_config = ConfigDict(frozen=True)

    rate: float = Field(gt=0, default=5.0)  # per second, process-wide
    concurrency: int = Field(gt=0, default=64)
    # One create request; an unknown outcome is recovered by looking the instance up by labels.
    request_timeout_s: float = Field(gt=0, default=60.0)


class ReapPacing(BaseModel):
    """How many deletions a backend confirms at once."""

    model_config = ConfigDict(frozen=True)

    concurrency: int = Field(gt=0, default=16)


class ExecPacing(BaseModel):
    """How often and how many at once a backend sends a command request."""

    model_config = ConfigDict(frozen=True)

    rate: float = Field(gt=0, default=500.0)  # per second
    concurrency: int = Field(gt=0, default=64)


@dataclass(frozen=True)
class Pacing:
    """The pace of a backend's own API calls: its setting, applied by the backend, not by the core."""

    create: CreatePacing = field(default_factory=CreatePacing)
    reap: ReapPacing = field(default_factory=ReapPacing)
    exec: ExecPacing = field(default_factory=ExecPacing)


DEFAULT_PACING = Pacing()


class BackendSettings(BaseModel):
    """Fields every backend table may have. Backends subclass this for their own keys; unknown keys are rejected.

    `endpoint` and `credential_env` are for a backend reached over HTTP with a credential; one that needs them
    declares them again without a default (OpenSandbox does), and one that needs neither (a local Docker daemon)
    leaves them unset.
    """

    # hide_input_in_errors: validation errors do not echo input, so a misplaced credential (e.g. unknown field
    # credential = "ak:sk") never reaches terminals or logs. Errors still carry the field path and reason.
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, allow_inf_nan=False)

    endpoint: str | None = None  # identifies the deployment
    credential_env: str | None = None  # None: the backend needs no credential

    @field_validator("endpoint")
    @classmethod
    def _endpoint(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"endpoint must be an http(s) URL: {value!r}")
        return value.rstrip("/")

    @field_validator("credential_env")
    @classmethod
    def _credential_env(cls, value: str) -> str:
        if not _ENV_NAME.fullmatch(value):
            # Do not echo the value: the most common mistake here is pasting the credential itself.
            raise ValueError(
                "credential_env must be an environment variable name ([A-Za-z_][A-Za-z0-9_]*), not the credential"
            )
        return value


@runtime_checkable
class Backend[S: BackendSettings](Protocol):
    """One sandbox platform: its settings table, what it can enforce, and how to build its `Platform` client."""

    settings_model: type[BackendSettings]

    def check(self, settings: S, cfg: PlatformConfig) -> list[str]: ...

    def capabilities(self, settings: S, cfg: PlatformConfig, caps: Capabilities) -> Capabilities: ...

    def image_configs(self, settings: S, cfg: PlatformConfig) -> ImageConfigSource: ...

    def pacing(self, settings: S) -> Pacing:
        """The rate and concurrency this backend gives its own create, delete and command requests."""

    def build(
        self,
        settings: S,
        cfg: PlatformConfig,
        *,
        clock: Clock,
        credential: str,
        caps: Capabilities,
        pacing: Pacing,
    ) -> Platform:
        """Construct a platform client. The caller owns it and calls `aclose()`."""
