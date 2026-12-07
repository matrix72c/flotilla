"""The `[backends.docker]` table."""

from __future__ import annotations

import posixpath

from pydantic import ConfigDict, Field, field_validator

from flotilla.backends import BackendSettings, CreatePacing, ExecPacing, Pacing, ReapPacing


class DockerSettings(BackendSettings):
    """`[backends.docker]`: a local Docker daemon, reached over its unix socket with no credential."""

    # `exec` is stored as `exec_` (a method name on the model); alias on the way out too.
    model_config = ConfigDict(
        extra="forbid", frozen=True, hide_input_in_errors=True, allow_inf_nan=False, serialize_by_alias=True
    )

    endpoint: None = None  # the daemon is `socket`
    credential_env: None = None  # the socket's permissions are the access control
    socket: str = "/var/run/docker.sock"
    create: CreatePacing = CreatePacing()
    reap: ReapPacing = ReapPacing()
    exec_: ExecPacing = Field(default=ExecPacing(), alias="exec")

    @field_validator("socket")
    @classmethod
    def _socket(cls, value: str) -> str:
        if not posixpath.isabs(value):
            raise ValueError("socket must be the absolute path of the Docker daemon's unix socket")
        return value

    def pacing(self) -> Pacing:
        return Pacing(create=self.create, reap=self.reap, exec=self.exec_)
