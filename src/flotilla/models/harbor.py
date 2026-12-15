"""The task format Flotilla reads (design 4.1): `task.toml`, its directory layout, and its paths.

Derived from Harbor (https://github.com/laude-institute/harbor), Apache License 2.0, version 0.26.0,
modified: the models and path helpers below are Harbor's `models/task/config.py`, `paths.py` and
`models/trial/artifact_manifest.py` without the parts Flotilla does not read. The license text is
in `LICENSES/harbor-Apache-2.0.txt`.

Every field accepted here is accepted as Harbor accepted it, with its defaults and validators, so
a task's hash is the same as the one Harbor's model would give. Flotilla's own extensions
(`[environment.services.<name>]`, `[verifier].setup_timeout_sec` and `collect_timeout_sec`) are left
out of a dump when unset, so a task that does not write them keeps that hash. Fields Flotilla cannot
honor are still refused by `flotilla.compose.definition`, not here.
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import stat
import tempfile
import tomllib
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from ipaddress import ip_address, ip_network
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pathspec import GitIgnoreSpec
from pydantic import BaseModel, Field, field_validator, model_validator

logger = logging.getLogger(__name__)

MAIN_SERVICE_NAME = "main"
ORG_NAME_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9._-]*/[a-zA-Z0-9][a-zA-Z0-9._-]*$"

_NETWORK_HOST_LABEL_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_COMPOSE_SERVICE_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
_WINDOWS_DRIVE_PATTERN = re.compile(r"^[A-Za-z]:[/\\]")
_HTTP_HEADER_NAME_PATTERN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_INVALID_ALLOWED_HOST_MESSAGE = (
    "allowed_hosts entries must be hostnames, IP addresses, or IP CIDR ranges, not URLs, ports, or paths."
)
_SENSITIVE_KEY_PATTERN = re.compile(r"(KEY|SECRET|TOKEN(?!S)|PASSWORD|CREDENTIAL|AUTH)", re.IGNORECASE)
_EMBEDDED_TEMPLATE_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_AUTH_SCHEME = r"[A-Za-z]+"
_NO_DEFAULT_TEMPLATE = r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::-)?\}"
_TEMPLATED_CREDENTIAL_PATTERN = re.compile(
    rf"\s*(?:{_AUTH_SCHEME}\s+)?{_NO_DEFAULT_TEMPLATE}(?:[\s:-]*{_NO_DEFAULT_TEMPLATE})*\s*"
)
_COOKIE_HEADERS = frozenset({"cookie", "set-cookie"})


class NetworkMode(StrEnum):
    NO_NETWORK = "no-network"
    PUBLIC = "public"
    ALLOWLIST = "allowlist"


def _validate_compose_service_name(value: str | None) -> str | None:
    if value is None:
        return value
    value = value.strip()
    if not _COMPOSE_SERVICE_NAME_PATTERN.match(value):
        raise ValueError(
            f"Invalid Docker Compose service name: {value!r}. Service names must start with an "
            "alphanumeric character and contain only alphanumeric characters, hyphens, underscores, and dots."
        )
    return value


def _normalize_ipv6_address(host: str) -> str | None:
    if "%" in host:
        return None
    try:
        address = ip_address(host)
    except ValueError:
        return None
    return None if address.version != 6 else address.compressed


def _normalize_ip_network(host: str) -> str | None:
    if "%" in host:
        return None
    try:
        network = ip_network(host, strict=True)
    except ValueError:
        return None
    return network.compressed


def _validate_allowed_host_names(hosts: list[str]) -> list[str]:
    """Hostnames, IP literals and CIDR ranges, normalized; anything else is refused."""
    normalized: list[str] = []
    for host in hosts:
        host = host.strip().lower().rstrip(".")
        if not host:
            raise ValueError("allowed_hosts entries must be non-empty hostnames.")
        if "/" in host:
            network = _normalize_ip_network(host)
            if network is None:
                raise ValueError(_INVALID_ALLOWED_HOST_MESSAGE)
            normalized.append(network)
            continue
        if ":" in host:
            address = _normalize_ipv6_address(host)
            if address is None:
                raise ValueError(_INVALID_ALLOWED_HOST_MESSAGE)
            normalized.append(address)
            continue
        if "[" in host or "]" in host:
            raise ValueError(_INVALID_ALLOWED_HOST_MESSAGE)
        if host.startswith("*."):
            suffix = host[2:]
            if not suffix:
                raise ValueError("allowed_hosts wildcard entries must include a hostname suffix.")
            try:
                ip_address(suffix)
            except ValueError:
                pass
            else:
                raise ValueError("allowed_hosts wildcard entries must target hostnames, not IP address literals.")
        elif "*" in host:
            raise ValueError("allowed_hosts wildcard entries must use a leading '*.' prefix.")
        else:
            suffix = host
        if not all(_NETWORK_HOST_LABEL_PATTERN.match(label) for label in suffix.split(".")):
            raise ValueError(
                "allowed_hosts entries must be IP addresses, IP CIDR ranges, or valid hostnames or leading "
                "wildcard host patterns containing only letters, digits, hyphens, and dots."
            )
        normalized.append(host)
    return normalized


def _validate_network_policy_fields(network_mode: NetworkMode | None, allowed_hosts: list[str] | None) -> None:
    if network_mode is None:
        if allowed_hosts is not None:
            raise ValueError("allowed_hosts is only valid when network_mode='allowlist'.")
        return
    if network_mode != NetworkMode.ALLOWLIST and allowed_hosts:
        raise ValueError("allowed_hosts is only valid when network_mode='allowlist'.")


class _AllowedHostsValidation:
    @field_validator("allowed_hosts")
    @classmethod
    def validate_host_names(cls, hosts: list[str] | None) -> list[str] | None:
        return None if hosts is None else _validate_allowed_host_names(hosts)


class PhaseNetworkPolicyConfig(_AllowedHostsValidation, BaseModel):
    """Network policy fields for `[agent]` and `[verifier]`, set only as an explicit phase override."""

    network_mode: NetworkMode | None = None
    allowed_hosts: list[str] | None = None

    @model_validator(mode="after")
    def validate_network_policy_fields(self) -> PhaseNetworkPolicyConfig:
        _validate_network_policy_fields(self.network_mode, self.allowed_hosts)
        return self


class BaselineNetworkPolicyConfig(_AllowedHostsValidation, BaseModel):
    """Network policy fields for an environment baseline; `public` unless the task says otherwise."""

    network_mode: NetworkMode = NetworkMode.PUBLIC
    allowed_hosts: list[str] | None = None

    @model_validator(mode="after")
    def validate_network_policy_fields(self) -> BaselineNetworkPolicyConfig:
        _validate_network_policy_fields(self.network_mode, self.allowed_hosts)
        return self


class TaskOS(StrEnum):
    LINUX = "linux"
    WINDOWS = "windows"


class Author(BaseModel):
    name: str
    email: str | None = None


class PackageInfo(BaseModel):
    """The `[task]` section: the task's identity in a registry."""

    name: str
    version: str | None = Field(default=None, min_length=1)
    description: str = ""
    authors: list[Author] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def validate_name_format(cls, v: str) -> str:
        if not re.match(ORG_NAME_PATTERN, v) or ".." in v:
            raise ValueError(
                "Package name must be in 'org/name' format with alphanumeric characters, hyphens, underscores, "
                f"and dots. Cannot start with a dot or contain '..'. Got: {v}"
            )
        return v


class SolutionConfig(BaseModel):
    env: dict[str, str] = Field(default_factory=dict)


class AgentConfig(PhaseNetworkPolicyConfig):
    timeout_sec: float | None = None
    user: str | int | None = None


class HealthcheckConfig(BaseModel):
    """Docker HEALTHCHECK semantics, run after the environment starts."""

    command: str
    interval_sec: float = 5.0
    timeout_sec: float = 30.0
    start_period_sec: float = 0.0
    start_interval_sec: float = 5.0
    retries: int = 3


class TpuSpec(BaseModel):
    type: str = Field(min_length=1)
    topology: str

    @field_validator("topology")
    @classmethod
    def _validate_topology(cls, v: str) -> str:
        v_clean = v.strip()
        if not re.match(r"^[1-9]\d*(x[1-9]\d*)+$", v_clean):
            raise ValueError(
                f"Invalid TPU topology '{v}': expected dimensions separated by 'x' with each dimension a positive "
                "integer (e.g., '2x4', '2x2x1', '4x4')."
            )
        return v_clean


def _normalize_cpus(value: int | float | None) -> int | float | None:
    """Collapse whole-number floats (``2.0``) to ``int``; reject NaN/infinity."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"cpus must be a finite number; got {value}.")
        if value.is_integer():
            return int(value)
    return value


def _parse_size_to_mb(size_str: str) -> int:
    size_str = size_str.strip().upper()
    if size_str.endswith("G"):
        return int(float(size_str[:-1]) * 1024)
    if size_str.endswith("M"):
        return int(float(size_str[:-1]))
    if size_str.endswith("K"):
        return int(float(size_str[:-1]) / 1024)
    raise ValueError(f"Invalid size format: {size_str}. Expected format like '1G', '512M', etc.")


class ServiceResourcesConfig(BaseModel):
    """`[environment.services.<name>]`: one service's size, with `[environment]`'s field names (Flotilla's)."""

    cpus: int | float | None = None
    memory_mb: int | None = None
    storage_mb: int | None = None
    gpus: int | None = None
    gpu_types: list[str] | None = None
    tpu: TpuSpec | None = None

    @field_validator("cpus")
    @classmethod
    def _normalize_cpu_count(cls, value: int | float | None) -> int | float | None:
        return _normalize_cpus(value)


class EnvironmentConfig(BaselineNetworkPolicyConfig):
    build_timeout_sec: float = 600.0
    docker_image: str | None = None
    os: TaskOS = TaskOS.LINUX
    cpus: int | float | None = None
    memory_mb: int | None = None
    storage_mb: int | None = None
    gpus: int | None = None
    gpu_types: list[str] | None = None
    tpu: TpuSpec | None = None
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    skills_dir: str | None = None
    healthcheck: HealthcheckConfig | None = None
    workdir: str | None = None
    services: dict[str, ServiceResourcesConfig] = Field(default_factory=dict, exclude_if=lambda v: not v)
    # Deprecated in Harbor: read by its migration to `network_mode` and never dumped.
    allow_internet: bool | None = Field(default=None, exclude=True)

    @field_validator("cpus")
    @classmethod
    def _normalize_cpu_count(cls, value: int | float | None) -> int | float | None:
        return _normalize_cpus(value)

    @field_validator("os", mode="before")
    @classmethod
    def normalize_os(cls, v: Any) -> Any:
        return v.lower() if isinstance(v, str) else v

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_resource_fields(cls, data: Any) -> Any:
        """Harbor's deprecated `memory` and `storage` sizes, in MB."""
        if not isinstance(data, dict):
            return data
        for legacy, current in (("memory", "memory_mb"), ("storage", "storage_mb")):
            if legacy not in data:
                continue
            size = data.pop(legacy)
            if isinstance(size, str):
                megabytes = _parse_size_to_mb(size)
                if current in data and data[current] != megabytes:
                    raise ValueError(
                        f"Conflicting '{legacy}' and '{current}' values: {legacy}={size!r} ({megabytes} MB) != "
                        f"{current}={data[current]!r}."
                    )
                data.setdefault(current, megabytes)
        return data


class VerifierEnvironmentMode(StrEnum):
    """Whether the verifier runs in the agent's environment or its own."""

    SHARED = "shared"
    SEPARATE = "separate"


class VerifierConfig(PhaseNetworkPolicyConfig):
    timeout_sec: float = 600.0
    # Flotilla's: the budgets of `tests/setup.py` and of collection; unset means `timeout_sec`.
    setup_timeout_sec: float | None = Field(default=None, exclude_if=lambda v: v is None)
    collect_timeout_sec: float | None = Field(default=None, exclude_if=lambda v: v is None)
    env: dict[str, str] = Field(default_factory=dict)
    user: str | int | None = None
    environment_mode: VerifierEnvironmentMode | None = None
    environment: EnvironmentConfig | None = None
    collect: list[VerifierCollectConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_mode_env_consistency(self) -> VerifierConfig:
        if self.environment_mode == VerifierEnvironmentMode.SHARED and self.environment is not None:
            raise ValueError(
                "[verifier].environment_mode='shared' is incompatible with [verifier.environment]; either omit "
                "the environment or set environment_mode='separate'."
            )
        return self


MCPTransport = Literal["stdio", "sse", "streamable-http"]


def is_sensitive_env_key(key: str) -> bool:
    return bool(_SENSITIVE_KEY_PATTERN.search(key))


def is_sensitive_header_name(name: str) -> bool:
    """HTTP headers that carry credentials."""
    return is_sensitive_env_key(name) or name.lower() in _COOKIE_HEADERS


def embedded_env_var_templates(value: str) -> list[tuple[str, str | None]]:
    """``(name, default_or_None)`` for each ``${VAR}`` template embedded in ``value``."""
    return [(match[1], match[2]) for match in _EMBEDDED_TEMPLATE_PATTERN.finditer(value)]


def has_literal_header_credential(name: str, value: str) -> bool:
    """Whether a header value holds a credential outside ``${VAR}`` references."""
    sensitive_header = is_sensitive_header_name(name)
    if any(
        default and (sensitive_header or is_sensitive_env_key(variable))
        for variable, default in embedded_env_var_templates(value)
    ):
        return True
    return sensitive_header and bool(value.strip()) and not _TEMPLATED_CREDENTIAL_PATTERN.fullmatch(value)


def resolve_embedded_env_vars(value: str, get_env: Callable[[str], str | None]) -> str:
    """Expand `${VAR}` and `${VAR:-default}` within a header value; no shell evaluates the value."""
    if "${" in _EMBEDDED_TEMPLATE_PATTERN.sub(" ", value):
        raise ValueError("Invalid environment variable template")

    def substitute(match: re.Match[str]) -> str:
        name, default = match.groups()
        if default is not None and "${" in default:
            raise ValueError("Invalid environment variable template")
        resolved = get_env(name)
        if resolved is not None:
            return resolved
        if default is not None:
            return default
        raise ValueError(f"Environment variable '{name}' is not set")

    return _EMBEDDED_TEMPLATE_PATTERN.sub(substitute, value)


class MCPServerConfig(BaseModel):
    """An MCP server an Agent may reach."""

    name: str
    transport: MCPTransport = "sse"
    url: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    # Left out of a dump when empty, as Harbor leaves it.
    headers: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)

    @field_validator("headers")
    @classmethod
    def validate_headers(cls, headers: dict[str, str]) -> dict[str, str]:
        for name, value in headers.items():
            if not _HTTP_HEADER_NAME_PATTERN.fullmatch(name):
                raise ValueError(f"Invalid MCP HTTP header name: {name!r}")
            if "\r" in value or "\n" in value:
                raise ValueError(f"MCP HTTP header '{name}' must not contain newlines")
            try:
                resolve_embedded_env_vars(value, lambda _: "")
            except ValueError as exc:
                raise ValueError(f"MCP HTTP header '{name}': {exc}") from exc
            # A task is saved and submitted as written, so it must hold the variable, not the credential.
            if has_literal_header_credential(name, value):
                raise ValueError(
                    f"MCP HTTP header '{name}' must reference credentials as ${{VAR}} without a default, such as "
                    "'Bearer ${TOKEN}'"
                )
        return headers

    @field_validator("transport", mode="before")
    @classmethod
    def normalize_transport(cls, value: Any) -> Any:
        return "streamable-http" if value == "http" else value

    @model_validator(mode="after")
    def validate_transport_fields(self) -> MCPServerConfig:
        if self.transport in ("sse", "streamable-http") and not self.url:
            raise ValueError(f"'url' is required for transport '{self.transport}'")
        if self.transport == "stdio" and not self.command:
            raise ValueError("'command' is required for transport 'stdio'")
        if self.transport == "stdio" and self.headers:
            raise ValueError("'headers' is only supported for HTTP MCP transports")
        return self


class ArtifactConfig(BaseModel):
    source: str
    destination: str | None = None
    exclude: list[str] = Field(default_factory=list)
    service: str | None = None

    @field_validator("service")
    @classmethod
    def _validate_service(cls, value: str | None) -> str | None:
        return _validate_compose_service_name(value)

    @field_validator("source")
    @classmethod
    def _validate_source(cls, value: str) -> str:
        if any(part == ".." for part in PurePosixPath(value).parts):
            raise ValueError(f"Artifact source must not contain '..' components, got: {value!r}")
        return value

    @field_validator("destination")
    @classmethod
    def _validate_destination(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if not value:
            return None
        if "\\" in value:
            raise ValueError(f"Artifact destination must use forward slashes as path separators, got: {value!r}")
        path = PurePosixPath(value)
        if path.is_absolute():
            raise ValueError(f"Artifact destination must be a relative path, got: {value!r}")
        if not path.parts:
            raise ValueError(f"Artifact destination must name a file or directory, got: {value!r}")
        if any(part == ".." for part in path.parts):
            raise ValueError(f"Artifact destination must not contain '..' components, got: {value!r}")
        if value.rstrip("/") == "manifest.json":
            raise ValueError("Artifact destination 'manifest.json' is reserved for the collection manifest.")
        return value

    @model_validator(mode="after")
    def _validate_sidecar_source(self) -> ArtifactConfig:
        if (
            self.service is not None
            and self.service != MAIN_SERVICE_NAME
            and not (self.source.startswith("/") or _WINDOWS_DRIVE_PATTERN.match(self.source))
        ):
            raise ValueError(
                f"Artifact source {self.source!r} collected from service {self.service!r} must be an absolute path."
            )
        return self


class VerifierCollectConfig(BaseModel):
    """A command run in one service after the agent phase ends, before artifacts are collected."""

    command: str
    service: str = MAIN_SERVICE_NAME
    timeout_sec: float = 60.0
    user: str | int | None = None

    @field_validator("service")
    @classmethod
    def _validate_service(cls, value: str) -> str:
        validated = _validate_compose_service_name(value)
        if validated is None:
            raise ValueError("Collect hook service must not be empty.")
        return validated


_INVALID_STEP_CHARACTERS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_WINDOWS_DEVICE_NAME = re.compile(r"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])$", re.IGNORECASE)


def validate_step_name(name: str) -> str:
    """Keep a step identifier usable as one directory name on every host OS."""
    if (
        not name.strip()
        or name in {".", ".."}
        or name.endswith((".", " "))
        or _INVALID_STEP_CHARACTERS.search(name)
        or _WINDOWS_DEVICE_NAME.fullmatch(name.partition(".")[0].rstrip(" "))
    ):
        raise ValueError(
            f"Invalid step name {name!r}: step names must be non-empty, portable directory names, without path "
            "separators, control characters, Windows reserved characters or device names, or trailing dots/spaces."
        )
    if len(name.encode("utf-8")) > 255:
        raise ValueError("Step names must be at most 255 UTF-8 bytes.")
    return name


def step_name_key(name: str) -> str:
    """Collisions on case-insensitive, Unicode-normalizing filesystems."""
    return unicodedata.normalize("NFC", name).casefold()


class StepConfig(BaseModel):
    name: str
    agent: AgentConfig = Field(default_factory=AgentConfig)
    verifier: VerifierConfig = Field(default_factory=VerifierConfig)
    min_reward: float | dict[str, float] | None = None
    healthcheck: HealthcheckConfig | None = None
    artifacts: list[str | ArtifactConfig] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return validate_step_name(value)


class MultiStepRewardStrategy(StrEnum):
    MEAN = "mean"
    FINAL = "final"


def effective_artifact_service(artifact: ArtifactConfig) -> str:
    """The compose service an artifact entry targets (defaults to main)."""
    return artifact.service or MAIN_SERVICE_NAME


def validate_artifact_entries(entries: list[str | ArtifactConfig]) -> None:
    """Refuse an artifact entry a sidecar service could not serve: its source must be absolute."""
    for entry in entries:
        artifact = entry if isinstance(entry, ArtifactConfig) else ArtifactConfig(source=entry)
        if effective_artifact_service(artifact) != MAIN_SERVICE_NAME and not (
            artifact.source.startswith("/") or _WINDOWS_DRIVE_PATTERN.match(artifact.source)
        ):
            raise ValueError(
                f"Artifact source {artifact.source!r} from service {artifact.service!r} must be an absolute path."
            )


class TaskConfig(BaseModel):
    """`task.toml` without `[[actors]]`, which is Flotilla's own extension."""

    schema_version: str = "1.4"
    task: PackageInfo | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    verifier: VerifierConfig = Field(default_factory=VerifierConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    environment: EnvironmentConfig = Field(default_factory=EnvironmentConfig)
    solution: SolutionConfig = Field(default_factory=SolutionConfig)
    source: str | None = None
    multi_step_reward_strategy: MultiStepRewardStrategy | None = None
    steps: list[StepConfig] | None = None
    artifacts: list[str | ArtifactConfig] = Field(default_factory=list)

    @field_validator("steps")
    @classmethod
    def validate_unique_step_names(cls, steps: list[StepConfig] | None) -> list[StepConfig] | None:
        seen: set[str] = set()
        for step in steps or []:
            key = step_name_key(step.name)
            if key in seen:
                raise ValueError(
                    f"Step names must be unique, including case and Unicode normalization variants: {step.name!r}"
                )
            seen.add(key)
        return steps

    @model_validator(mode="before")
    @classmethod
    def handle_version_rename(cls, data: Any) -> Any:
        if isinstance(data, dict) and "version" in data:
            data.setdefault("schema_version", data.pop("version"))
        return data

    @model_validator(mode="after")
    def validate_artifact_structure(self) -> TaskConfig:
        validate_artifact_entries(self.artifacts)
        for step in self.steps or []:
            validate_artifact_entries([*self.artifacts, *step.artifacts])
        return self

    @model_validator(mode="after")
    def handle_deprecated_environment_allow_internet(self) -> TaskConfig:
        verifier_environment = self.verifier.environment
        for config, allow_internet in (
            (self.environment, self.environment.allow_internet),
            (verifier_environment, None if verifier_environment is None else verifier_environment.allow_internet),
        ):
            self._apply_legacy_allow_internet(config, allow_internet)
        self.environment.allow_internet = None
        if self.verifier.environment is not None:
            self.verifier.environment.allow_internet = None
        return self

    @staticmethod
    def _apply_legacy_allow_internet(config: EnvironmentConfig | None, allow_internet: bool | None) -> None:
        if config is None or allow_internet is None:
            return
        if "network_mode" in config.model_fields_set or config.allowed_hosts is not None:
            return
        config.network_mode = NetworkMode.PUBLIC if allow_internet else NetworkMode.NO_NETWORK

    @classmethod
    def model_validate_toml(cls, toml_data: str) -> TaskConfig:
        return cls.model_validate(tomllib.loads(toml_data))


class TaskPaths:
    """The files of one task directory."""

    CONFIG_FILENAME = "task.toml"
    TRAJECTORY_FILENAME = "trajectory.json"

    def __init__(self, task_dir: Path | str):
        self.task_dir = Path(task_dir).resolve()

    def validate_input_tree(self, path: Path, *, exclude: Callable[[Path], bool] | None = None) -> None:
        _validate_input_tree(path, self.task_dir, exclude=exclude)

    @property
    def config_path(self) -> Path:
        return self.task_dir / self.CONFIG_FILENAME

    @property
    def trajectory_path(self) -> Path:
        return self.task_dir / self.TRAJECTORY_FILENAME

    @property
    def environment_dir(self) -> Path:
        return self.task_dir / "environment"

    @property
    def tests_dir(self) -> Path:
        return self.task_dir / "tests"

    @property
    def test_path(self) -> Path:
        return self.tests_dir / "test.sh"

    @property
    def discovered_test_path(self) -> Path | None:
        """The test script that exists, if any; a Linux target runs `.sh`."""
        return self.test_path if self.test_path.exists() else None

    def test_path_for(self, task_os: TaskOS | None) -> Path:
        """The test script path a target OS runs, whether or not it exists."""
        return (self.tests_dir / "test.bat") if task_os == TaskOS.WINDOWS else self.test_path

    def discovered_test_path_for(self, task_os: TaskOS | None) -> Path | None:
        return (self.tests_dir / "test.bat") if task_os == TaskOS.WINDOWS else self.discovered_test_path

    @property
    def steps_dir(self) -> Path:
        return self.task_dir / "steps"

    def _step_path(self, step_name: str, *parts: str) -> Path:
        validate_step_name(step_name)
        step_dir = self.steps_dir / step_name
        path = step_dir.joinpath(*parts)
        for candidate in (step_dir, path):
            if not candidate.resolve().is_relative_to(self.task_dir):
                raise ValueError(f"Step input paths must stay within the task: {candidate}")
        return path

    def step_tests_dir(self, step_name: str) -> Path:
        return self._step_path(step_name, "tests")

    def step_test_path_for(self, step_name: str, task_os: TaskOS | None) -> Path:
        name = "test.bat" if task_os == TaskOS.WINDOWS else "test.sh"
        return self._step_path(step_name, "tests", name)

    def discovered_step_test_path_for(self, step_name: str, task_os: TaskOS | None) -> Path | None:
        test = self.step_test_path_for(step_name, task_os)
        return test if test.exists() else None


def _validate_input_tree(path: Path, root: Path, *, exclude: Callable[[Path], bool] | None = None) -> None:
    """Every input stays within the task, including the descendants of a directory link, with no cycles.
    The entry path and links are resolved; a directory reached without following a link and the plain
    files in it are inside the task by construction, and resolving every file costs a lstat per path
    component per file, which is what a walk over an init volume of a thousand files spends on a
    network file system. Children are visited by the path they are reached through, so `exclude` sees
    the same paths as the selection it guards."""
    root = root.resolve()
    checked: set[Path] = set()

    def visit(candidate: Path, ancestors: frozenset[Path], entry: bool) -> None:
        if exclude is not None and exclude(candidate):
            return
        resolved = candidate.resolve() if entry or candidate.is_symlink() else candidate
        if not resolved.is_relative_to(root):
            raise ValueError(f"Input paths must stay within the task: {candidate}")
        if not resolved.is_dir():
            return
        if resolved in ancestors:
            raise ValueError(f"Input directory links must not form cycles: {candidate}")
        if exclude is None and resolved in checked:
            return
        with os.scandir(candidate) as children:
            for child in children:
                if child.is_symlink() or child.is_dir():
                    visit(Path(child.path), ancestors | {resolved}, False)
        checked.add(resolved)

    visit(path, frozenset(), True)


def validate_output_path(path: Path, root: Path) -> None:
    """Allow a caller-selected root, but no redirected descendants."""
    if path.resolve() != root.resolve() / path.relative_to(root):
        raise ValueError(f"Output paths must not traverse symlinks: {path}")


def directory_move_plan(src: Path, dst: Path) -> list[tuple[Path, Path]]:
    """Validate every traversed directory, then return the entries to move from `src` into `dst`."""
    source, destination = src.resolve(), dst.resolve()
    if source.is_relative_to(destination) or destination.is_relative_to(source):
        raise ValueError(f"Move source and destination must not overlap: {src}, {dst}")
    moves: list[tuple[Path, Path]] = []

    def visit(origin: Path, target: Path) -> None:
        validate_output_path(origin, src)
        validate_output_path(target, dst)
        if target.exists() and not target.is_dir():
            raise ValueError(f"Move destination must be a directory: {target}")
        if not origin.exists():
            return
        for item in origin.iterdir():
            moves.append((item, target / item.name))

    visit(src, dst)
    return moves


@dataclass(frozen=True)
class FileSelection:
    """Entries retained under a source directory, relative to it."""

    source_dir: Path
    relative_paths: tuple[Path, ...]
    includes_all_entries: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        for path in self.relative_paths:
            if path.anchor or ".." in path.parts:
                raise ValueError(f"Selection entries must be source-relative: {path}")
        if Path(".") in self.relative_paths:
            raise ValueError("Selection entries must not include the source root")


def select_files(source_dir: Path | str, *, exclude: Callable[[Path], bool] | None = None) -> FileSelection:
    """Select entries without copying contents or following descendant links."""
    source_dir = Path(os.path.abspath(source_dir))
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Source directory {source_dir} does not exist")
    if exclude is not None and exclude(source_dir):
        return FileSelection(source_dir, ())

    retained: list[Path] = []
    includes_all_entries = True

    def visit(directory: Path) -> None:
        nonlocal includes_all_entries
        for path in sorted(directory.iterdir()):
            relative_path = path.relative_to(source_dir)
            if exclude is not None and exclude(path):
                includes_all_entries = False
                continue
            retained.append(relative_path)
            if path.is_dir() and not path.is_symlink():
                visit(path)

    visit(source_dir)
    return FileSelection(source_dir, tuple(retained), includes_all_entries=includes_all_entries)


@contextmanager
def selected_directory(selection: FileSelection) -> Iterator[Path]:
    """Yield the original tree, or a filtered tree for a consumer that takes a directory.

    Derived from Harbor and run on the host: entries are linked into a scratch tree, symlinks are
    kept as links, and a FIFO stays a FIFO. Refused entries raise before anything is staged.
    """
    if selection.includes_all_entries:
        yield selection.source_dir
        return

    source_dir = Path(os.path.abspath(selection.source_dir))
    source_root = source_dir.resolve()
    symlinks = {path for path in selection.relative_paths if (source_dir / path).is_symlink()}
    for path in selection.relative_paths:
        if any(parent in symlinks for parent in path.parents):
            raise ValueError(f"Selection entries must not descend into symlinks: {path}")

    with tempfile.TemporaryDirectory(prefix="flotilla-selected-") as temporary:
        directory = Path(temporary) / source_dir.name
        created_directories: set[Path] = set()
        directory_sources: dict[Path, Path] = {directory: source_root}
        unpreserved_groups: set[int] = set()

        def copy_metadata(source: Path, destination: Path) -> None:
            if os.name != "nt":
                group = source.lstat().st_gid
                if destination.lstat().st_gid != group:
                    try:
                        os.chown(destination, -1, group, follow_symlinks=False)
                    except (OSError, NotImplementedError) as error:
                        if group not in unpreserved_groups:
                            unpreserved_groups.add(group)
                            logger.warning(
                                "Cannot preserve group %s while staging %s; group-based access may change: %s",
                                group,
                                source_dir,
                                error,
                            )
            # Changing group can clear special permission bits.
            shutil.copystat(source, destination, follow_symlinks=False)

        def make_directory(path: Path) -> None:
            missing = []
            while not path.exists():
                missing.append(path)
                path = path.parent
            for parent in reversed(missing):
                parent.mkdir()
                created_directories.add(parent)

        try:
            make_directory(directory)
            for relative_path in selection.relative_paths:
                source = source_dir / relative_path
                destination = directory / relative_path
                make_directory(destination.parent)
                if source.is_symlink():
                    destination.symlink_to(os.readlink(source), target_is_directory=source.is_dir())
                    copy_metadata(source, destination)
                elif source.is_dir():
                    make_directory(destination)
                    directory_sources[destination] = source
                elif stat.S_ISFIFO(source.lstat().st_mode):
                    os.mkfifo(destination)
                    copy_metadata(source, destination)
                elif os.name != "nt" and source.is_file():
                    try:
                        os.link(source, destination)
                    except OSError:
                        shutil.copyfile(source, destination)
                        copy_metadata(source, destination)
                else:
                    shutil.copyfile(source, destination)
                    copy_metadata(source, destination)

            for destination, source in sorted(
                directory_sources.items(), key=lambda item: len(item[0].parts), reverse=True
            ):
                copy_metadata(source, destination)
            yield directory
        finally:
            # TemporaryDirectory may chmod files on failure; never let it chmod hardlinks.
            for path in sorted(created_directories, key=lambda path: len(path.parts)):
                if not path.is_symlink() and path.is_dir():
                    path.chmod(path.stat().st_mode | stat.S_IRWXU)


class TaskFileFilter:
    """Select a task's test and solution inputs under the `.harborignore` rules of their directories."""

    IGNORE_FILENAME = ".harborignore"
    _IGNORE_SCOPES = GitIgnoreSpec.from_lines(("/tests/", "/solution/", "/steps/*/tests/", "/steps/*/solution/"))

    def __init__(self, task_dir: Path | str):
        self.task_dir = Path(task_dir).resolve()
        self._ignore_specs: dict[Path, GitIgnoreSpec] = {}

    def ignore_rules(self, directory: Path) -> GitIgnoreSpec | None:
        """Load a directory's rules, or None outside the scopes a task's ignore file applies to."""
        relative_path = directory.relative_to(self.task_dir)
        if not self._IGNORE_SCOPES.match_file(relative_path.as_posix() + "/"):
            return None
        if directory in self._ignore_specs:
            return self._ignore_specs[directory]
        ignore_path = directory / self.IGNORE_FILENAME
        _validate_input_tree(ignore_path, self.task_dir)
        if (ignore_path.exists() or ignore_path.is_symlink()) and not ignore_path.is_file():
            raise ValueError(f"Ignore rules must be a regular file: {ignore_path}")
        patterns = ignore_path.read_text().splitlines() if ignore_path.exists() else []
        spec = GitIgnoreSpec.from_lines(patterns)
        self._ignore_specs[directory] = spec
        return spec

    def _matches(self, path: Path) -> bool:
        relative_path = path.relative_to(self.task_dir)
        if relative_path.name == self.IGNORE_FILENAME:
            return True
        suffix = "/" if path.is_dir() else ""
        if not self._IGNORE_SCOPES.match_file(relative_path.as_posix() + suffix):
            return False

        specs: list[tuple[Path, GitIgnoreSpec]] = []
        candidate = self.task_dir
        for part in relative_path.parts:
            spec = self.ignore_rules(candidate)
            if spec is not None:
                specs.append((candidate, spec))
            candidate /= part
            suffix = "/" if candidate != path or path.is_dir() else ""
            if not self._IGNORE_SCOPES.match_file(candidate.relative_to(self.task_dir).as_posix() + suffix):
                continue
            excluded = False
            for directory, spec in specs:
                match = spec.check_file(candidate.relative_to(directory).as_posix() + suffix)
                if match.include is not None:
                    excluded = match.include
            if excluded:
                return True
        return False

    def is_excluded(self, path: Path) -> bool:
        """Whether a task path, or the task-internal link it resolves to, is ignored."""
        path = Path(os.path.abspath(path))
        if not path.is_relative_to(self.task_dir):
            return False
        if self._matches(path):
            return True
        resolved = path.resolve()
        return resolved != path and resolved.is_relative_to(self.task_dir) and self._matches(resolved)

    def require_included(self, path: Path) -> None:
        if self.is_excluded(path):
            relative_path = Path(os.path.abspath(path)).relative_to(self.task_dir)
            raise ValueError(f"Required task input is excluded by {self.IGNORE_FILENAME}: {relative_path.as_posix()}")

    def select(self, source_dir: Path) -> FileSelection:
        """Validate and select a task input tree."""
        source_dir = Path(os.path.abspath(source_dir))
        if not source_dir.is_relative_to(self.task_dir):
            raise ValueError(f"Input paths must stay within the task: {source_dir}")
        _validate_input_tree(source_dir, self.task_dir, exclude=self.is_excluded)
        return select_files(source_dir, exclude=self.is_excluded)


class EnvironmentPaths:
    """Harbor's paths inside the sandbox; Flotilla's task images follow the same layout."""

    LOGS_DIR = PurePosixPath("/logs")
    AGENT_DIR = LOGS_DIR / "agent"
    USER_AGENT_DIR = LOGS_DIR / "user-agent"
    VERIFIER_DIR = LOGS_DIR / "verifier"
    ARTIFACTS_DIR = LOGS_DIR / "artifacts"
    TESTS_DIR = PurePosixPath("/tests")
    REWARD_TEXT_PATH = VERIFIER_DIR / "reward.txt"
    REWARD_JSON_PATH = VERIFIER_DIR / "reward.json"


class ArtifactManifestEntry(BaseModel):
    """One collection attempt, as `artifacts/manifest.json` records it."""

    source: str
    destination: str
    type: Literal["file", "directory"]
    status: Literal["ok", "failed", "empty", "skipped"]
    service: str | None = None
    """Compose service the artifact was collected from. None means main."""
    exclude: list[str] | None = None
    """Effective directory exclusions. None identifies a legacy manifest."""
