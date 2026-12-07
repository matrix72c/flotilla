"""The `[section]` tables of a deployment file: one model each, with their own validation."""

from __future__ import annotations

import os
import posixpath
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from flotilla.platform.base import RESERVED_MOUNTS, overlaps
from flotilla.platform.opensandbox.storage import StorageSettings, check_claim_name, check_host_path, check_root_subpath

PositiveFloat = Annotated[float, Field(gt=0)]
PositiveInt = Annotated[int, Field(gt=0)]


class ConfigError(ValueError):
    """Config does not match the deployment; provider `start` refuses. Lists every problem, not just the first."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("configuration validation failed:\n- " + "\n- ".join(problems))
        self.problems = problems


class _Model(BaseModel):
    # hide_input_in_errors: validation errors do not echo input, so a misplaced credential (e.g. unknown field
    # credential = "ak:sk") never reaches terminals or logs. Errors still carry the field path and reason.
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, allow_inf_nan=False)


class StorageSandbox(_Model):
    """`[storage.sandbox]`: the image and TTL of the storage sandboxes, temporary instances that mount the work
    storage root for each file operation on it (seeding a trial volume, `flotilla gc`)."""

    image: str = ""  # storage sandbox image (repo@sha256:..., ships /.flotilla/bin/busybox); required by provider
    ttl_s: PositiveInt = 600  # platform TTL; a sandbox is deleted as soon as its caller is done with it


class Storage(_Model):
    volumes: Literal["host", "pvc"] = "host"
    host_path: str = ""
    claim_name: str = ""
    root_subpath: str = ""
    #: Only the work storage (`[storage]`) has one: inputs are mounted, never written.
    sandbox: StorageSandbox | None = None

    @model_validator(mode="after")
    def _storage(self) -> Storage:
        if self.volumes == "host":
            if self.claim_name:
                raise ValueError("storage.volumes = host does not use claim_name")
            check_host_path(self.host_path)
        elif self.volumes == "pvc":
            if self.host_path:
                raise ValueError("storage.volumes = pvc does not use host_path")
            check_claim_name(self.claim_name)
        else:
            raise ValueError(f"storage.volumes must be host or pvc: {self.volumes!r}")
        check_root_subpath(self.root_subpath)
        return self

    def settings(self) -> StorageSettings:
        return StorageSettings(
            volumes=self.volumes, host_path=self.host_path, claim_name=self.claim_name, root_subpath=self.root_subpath
        )


class Registry(_Model):
    """Read-only registry access, for the image configs the platform does not read itself.

    Credentials are not here: a deployment file goes into version control with a recipe, and a
    registry password must not travel with it. Each host names an environment variable holding
    `username:password`, read when a client is constructed.
    """

    #: Registry host -> name of the environment variable holding `username:password` for it.
    credential_envs: dict[str, str] = Field(default_factory=dict)
    #: Where to keep image configs between runs. A digest names one config forever, so entries
    #: never expire; without a path they live in memory for the life of the client only.
    config_cache: Path | None = None

    def credentials(self) -> dict[str, tuple[str, str]]:
        """Each host's credential, read from its environment variable; an unset one is skipped."""
        out: dict[str, tuple[str, str]] = {}
        for host, variable in self.credential_envs.items():
            value = os.environ.get(variable)
            if not value:
                continue
            user, separator, password = value.partition(":")
            if not separator or not user:
                raise ConfigError([f"{variable} must hold `username:password` for registry {host}"])
            out[host] = (user, password)
        return out


class Runtime(_Model):
    """The run's own limits: how long an opened environment may live, and one command's defaults."""

    run_timeout_s: PositiveFloat = 21600.0
    exec_default_timeout_s: PositiveFloat = 300.0
    cancel_confirm_timeout_s: PositiveFloat = 15.0
    exec_output_limit_bytes: PositiveInt = 8 * 1024 * 1024
    check_timeout_s: PositiveFloat = 60.0
    close_timeout_s: PositiveFloat = 60.0  # release: stop the processes, delete the instances, confirm


class Process(_Model):
    poll_interval: PositiveFloat = 2.0


class Transfer(_Model):
    """Client-side transfer settings: where a sandbox keeps its transfer scratch.

    A read-only-root sandbox ignores `scratch_dir` and keeps its scratch in its `/.flotilla` tmpfs,
    the one writable directory it is sure to have.
    """

    scratch_dir: str = "/tmp"

    @field_validator("scratch_dir")
    @classmethod
    def _scratch_dir(cls, value: str) -> str:
        if not value.startswith("/") or value.startswith("//") or posixpath.normpath(value) != value:
            raise ValueError("transfer.scratch_dir must be a canonical absolute path")
        if any(overlaps(value, reserved) for reserved in RESERVED_MOUNTS):
            raise ValueError(f"transfer.scratch_dir must not overlap {RESERVED_MOUNTS}")
        return value


class Reaper(_Model):
    gc_window: PositiveFloat = 180.0  # W: two observations this far apart, both without units, collect a launch
    renew_before_s: PositiveFloat = 600
    renew_margin_s: PositiveFloat = 120
    trial_ttl: PositiveInt = 1800  # platform TTL per instance; long trials renew


class PlatformFacts(_Model):
    """Platform properties a request cannot discover, so the deployment states them.

    Everything a platform either does or refuses is assumed available instead: asking for a device
    it has no runtime for, or a tmpfs it cannot mount, fails at create, and a clear refusal beats a
    report that was right last month. What cannot work that way is a number a request has to be
    built around -- how long a listing lags, how large a TTL may be -- because getting one wrong
    does not refuse anything, it just misbehaves later.
    """

    #: How long after a create request a listing can still first reveal the instance. GC waits
    #: this out before collecting, so a value below the truth can collect a live launch.
    list_visibility_s: PositiveFloat = 30.0
    #: The largest TTL the platform grants an instance, if it caps them. A trial's TTL is clamped
    #: to it, so a value above the truth lets a sandbox expire while its trial is still running.
    max_ttl_s: PositiveInt | None = None
    #: Longest label value the platform stores; longer values are truncated to fit.
    max_label_value_len: Annotated[int, Field(ge=63)] = 63
    #: Most instances the platform will put in one connected group.
    link_max_members: Annotated[int, Field(ge=2)] = 9
