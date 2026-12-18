"""The `[opensandbox]` table: the built-in backend's settings."""

from __future__ import annotations

import ipaddress
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from flotilla.backends import BackendSettings, CreatePacing, ExecPacing, Pacing, ReapPacing
from flotilla.models.harbor import normalize_allowed_hosts
from flotilla.platform.opensandbox.filesystem import FilesystemProtocol

PositiveInt = Annotated[int, Field(gt=0)]


class _Model(BaseModel):
    # hide_input_in_errors: validation errors do not echo input, so a misplaced credential (e.g. unknown field
    # credential = "ak:sk") never reaches terminals or logs. Errors still carry the field path and reason.
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, allow_inf_nan=False)


class OpenSandboxNetwork(_Model):
    link: Literal["cidr", "sandbox"] = "cidr"
    ingress: Literal["deployment", "sandbox"] = "deployment"
    sandbox_cidrs: tuple[str, ...] = ()
    platform_cidrs: tuple[str, ...] = ()
    max_rules: PositiveInt = 4096
    egress_allowlist: tuple[str, ...] | None = None

    @field_validator("egress_allowlist")
    @classmethod
    def _egress(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is None:
            return None
        hosts = normalize_allowed_hosts(value)
        if any(host.endswith("/0") for host in hosts):
            raise ValueError("egress_allowlist cannot contain a catch-all CIDR")
        return tuple(hosts)

    @field_validator("sandbox_cidrs", "platform_cidrs")
    @classmethod
    def _cidrs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for cidr in value:
            ipaddress.ip_network(cidr, strict=False)
        return value


class OpenSandbox(BackendSettings):
    """`[opensandbox]`: the built-in backend's table."""

    # `exec` is stored as `exec_` (a method name on the model); alias on the way out too, so
    # `model_dump` reads back through `from_mapping`.
    model_config = ConfigDict(
        extra="forbid", frozen=True, hide_input_in_errors=True, allow_inf_nan=False, serialize_by_alias=True
    )

    endpoint: str
    credential_env: str
    extensions: dict[str, Any] = Field(default_factory=dict)
    privileged_extensions: dict[str, Any] = Field(default_factory=dict)
    network: OpenSandboxNetwork = OpenSandboxNetwork()
    filesystem_protocol: FilesystemProtocol = "upstream"
    create_fields: dict[str, Any] = Field(default_factory=dict)
    group_extension: str | None = (
        None  # `extensions` key for the placement group; unset if the deployment lacks group scheduling
    )
    # Connections per HTTP pool (control plane, internal commands, user commands). Requests beyond it wait in
    # flotilla before their deadlines start.
    max_connections: PositiveInt = 100
    # The pace this backend gives its own API calls: creates, deletions and commands. `exec_` is `[opensandbox.exec]`,
    # the name of a builtin method on a model.
    create: CreatePacing = CreatePacing()
    reap: ReapPacing = ReapPacing()
    exec_: ExecPacing = Field(default=ExecPacing(), alias="exec")
    # Classes of instance whose create declares uid/gid/mode on volume entries, so the mount point is owned by
    # the service uid instead of the platform default root: "ordinary" or "privileged" (privileged runtime or
    # devices). Requires platform support for declared volume ownership; unset keeps the wire unchanged.
    volume_ownership: tuple[Literal["ordinary", "privileged"], ...] = ()

    def pacing(self) -> Pacing:
        return Pacing(create=self.create, reap=self.reap, exec=self.exec_)
