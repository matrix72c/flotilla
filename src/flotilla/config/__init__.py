"""Deployment configuration, explicit policy validation, and runtime settings.

The `[section]` tables live in `flotilla.config.sections`; the built-in backend's settings and
class live with the backend in `flotilla.platform.opensandbox`. This module holds the platform
schema that ties them together, the backend registry, and the `flotilla.config` import surface.
"""

from __future__ import annotations

import logging
import os
import re
import tomllib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from pydantic import Field, ValidationError, model_validator

from flotilla.backends import BUILTIN, Backend, BackendSettings
from flotilla.capabilities import ExternalTarget, IsolationEvidence, ProbeSettings
from flotilla.config.sections import (
    AgentOverlay,
    AgentRuntime,
    ConfigError,
    Limits,
    Network,
    PlatformFacts,
    Prepare,
    Probe,
    ProbeTarget,
    Process,
    Reaper,
    Registry,
    Resource,
    ResourceDefaults,
    Runtime,
    RuntimeLayerBinding,
    Security,
    Share,
    Storage,
    TaskResources,
    Timeouts,
    Transfer,
    _Model,
)
from flotilla.core.anchor import AnchorSettings
from flotilla.core.reaper import ReaperSettings
from flotilla.core.runtime import MonitorSettings
from flotilla.core.trial import TrialSettings
from flotilla.models.paths import RESERVED, relative_path
from flotilla.platform.base import (
    DEVICES,
    WORK_ROOT,
    Capabilities,
    Clock,
    ExternalPolicy,
    Platform,
    Resources,
    check_root_name,
)
from flotilla.platform.opensandbox import ExecdSettings, NetworkSettings, StorageSettings
from flotilla.platform.opensandbox.backend import OpenSandboxBackend
from flotilla.platform.opensandbox.filesystem import FilesystemSettings
from flotilla.platform.opensandbox.settings import OpenSandbox, OpenSandboxExecd, OpenSandboxNetwork

if TYPE_CHECKING:
    # Modules, not packages: importing this file must not pull the Compose parser in at runtime.
    from flotilla.compose.plan_task import ImageConfigSource
    from flotilla.compose.task import HarborTask
    from flotilla.models.plan import TrialPlan


class PlatformConfig(_Model):
    """One platform's configuration: the schema `from_toml` and `from_mapping` validate.

    A site writes it as a TOML file, because the file is the form a spec takes across
    processes -- `flotilla gc`, a Harbor worker, an operator's shell. A program holding
    the values constructs the model directly; nothing distinguishes the two afterwards.
    """

    backend: str = BUILTIN
    opensandbox: OpenSandbox | None = None  # built-in backend table
    # Third-party backend tables, validated by the selected backend's settings model.
    backends: dict[str, dict[str, Any]] = Field(default_factory=dict)
    storage: Storage
    # Named read-only roots for external read-only payloads (e.g. an owner's storage shared
    # read-only with this deployment, or the agent runtime layers). Launch, trial and share
    # state always stay on `storage`.
    inputs: dict[str, Storage] = Field(default_factory=dict)
    # Typed agent runtime layer bindings (see AgentRuntime); never interpreted beyond shape and roots.
    agent_runtime: AgentRuntime | None = None
    prepare: Prepare = Prepare()
    platform: PlatformFacts = PlatformFacts()
    probe: Probe = Probe()
    share: Share = Share()
    registry: Registry = Registry()
    network: Network = Network()
    security: Security = Security()
    runtime_params: dict[str, str] = Field(default_factory=dict)
    agent_overlay: AgentOverlay = AgentOverlay()
    runtime: Runtime = Runtime()
    limits: Limits = Limits()
    timeouts: Timeouts = Timeouts()
    process: Process = Process()
    transfer: Transfer = Transfer()
    reaper: Reaper = Reaper()
    resources: ResourceDefaults = ResourceDefaults()

    @model_validator(mode="after")
    def _local_roots(self) -> PlatformConfig:
        """A client-side path must be absolute: a spec outlives the directory it was written in.

        A relative one used to resolve against the deployment file's directory. Without that file
        there is no such anchor, and resolving against the working directory would make one spec
        mean different things in the client, a Harbor worker and `flotilla gc`.
        """
        relative: list[str] = []
        if self.agent_runtime is not None:
            relative += [
                f"agent_runtime.layers.{n}"
                for n, layer in self.agent_runtime.layers.items()
                if layer.local_root is not None and not layer.local_root.is_absolute()
            ]
        if relative:
            raise ValueError(f"local_root must be an absolute path: {', '.join(sorted(relative))}")
        return self

    @model_validator(mode="after")
    def _timing_against_platform(self) -> PlatformConfig:
        """Reaper timing has to fit the platform's own numbers, which `[platform]` states."""
        problems = []
        visibility = self.platform.list_visibility_s
        if not self.reaper.grace + visibility < self.reaper.gc_window:
            problems.append(
                f"requires reaper.grace + platform.list_visibility_s < reaper.gc_window ({self.reaper.grace} + "
                f"{visibility} >= {self.reaper.gc_window})"
            )
        max_ttl = self.platform.max_ttl_s
        if max_ttl is not None and self.reaper.anchor_ttl > max_ttl:
            problems.append(f"reaper.anchor_ttl {self.reaper.anchor_ttl} exceeds platform.max_ttl_s {max_ttl}")
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @model_validator(mode="before")
    @classmethod
    def _removed(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and "preparation" in data:
            raise ValueError(
                "[preparation] was removed: open no longer builds images. Move concurrency to "
                "[prepare] (the management anchor) and timeout_s to runtime.startup_timeout_s"
            )
        if isinstance(data, Mapping) and "datasets" in data:
            raise ValueError(
                "[datasets] was removed: task files are read from the task directory the run names and "
                "uploaded into each sandbox, so nothing is published or mounted per dataset. Pass the "
                "task directory (or dataset root) to the run or `flotilla inspect` instead"
            )
        if isinstance(data, Mapping) and "voyager" in data:
            raise ValueError(
                "[voyager] was replaced by the typed [agent_runtime] section: move runtime layer bindings to "
                "[agent_runtime.layers.<name>] with `input` naming an [inputs.<name>] root; agent identity and "
                "runtime paths belong to the consumer, not the deployment"
            )
        return data

    @model_validator(mode="after")
    def _local(self) -> PlatformConfig:
        for name in self.inputs:
            check_root_name(name)
            if name == WORK_ROOT:
                raise ValueError(f"[inputs.{WORK_ROOT}] is reserved for [storage]")
        if self.agent_runtime is not None:
            for name in self.agent_runtime.layers:
                check_root_name(name)
            selected = self.agent_runtime.input
            if selected is not None and selected not in self.inputs:
                raise ValueError(f"agent_runtime.input names no [inputs.{selected}]")
        backend = backend_of(self.backend)
        if self.backend == BUILTIN:
            if self.backends:
                raise ValueError("[backends.*] tables are only read for third-party backends; use [opensandbox]")
            if self.opensandbox is None:
                raise ValueError("[opensandbox] is required (or select another backend with backend = ...)")
        else:
            if self.opensandbox is not None:
                raise ValueError(f"[opensandbox] is set but backend = {self.backend!r}")
            if self.backend not in self.backends:
                raise ValueError(f"backend = {self.backend!r} requires a [backends.{self.backend}] table")
            if unused := sorted(set(self.backends) - {self.backend}):
                raise ValueError(f"[backends.*] tables for unselected backends: {', '.join(unused)}")
        problems = backend.check(self.backend_settings, self)
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @classmethod
    def from_toml(cls, path: str | Path) -> PlatformConfig:
        """Load a platform's TOML file, the form a spec takes across processes.

        `flotilla gc` exists precisely because a crashed launch leaves nobody to call the SDK,
        and a Harbor worker starts with no spec but a path: both load the same file the client
        loaded. Reading the file is as trusted as the recipe that holds it.
        """
        try:
            with open(path, "rb") as handle:
                data = tomllib.load(handle)
        except OSError as exc:
            raise ConfigError([f"cannot read {path}: {exc}"]) from exc
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError([f"{path} is not valid TOML: {exc}"]) from exc
        return cls.model_validate(data)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> PlatformConfig:
        """Validate a mapping as a spec, the inverse of `model_dump(mode="json")`.

        For a caller holding a spec as plain data: a recipe reading its own file, or a process
        receiving one over a wire. A spec names no relative path, so nothing has to be resolved
        on the way in or out.
        """
        return cls.model_validate(data)

    @property
    def backend_settings(self) -> BackendSettings:
        """The selected backend's validated table: `[opensandbox]` or `[backends.<name>]`."""
        if self.backend == BUILTIN:
            return self.opensandbox_settings()
        table = self.backends[self.backend]
        try:
            return backend_of(self.backend).settings_model.model_validate(table)
        except ValidationError as exc:
            # Re-raise with the TOML path; `hide_input_in_errors` keeps values out of the message.
            prefix = f"backends.{self.backend}"
            raise ValueError(
                "; ".join(f"{'.'.join([prefix, *map(str, e['loc'])])}: {e['msg']}" for e in exc.errors())
            ) from None

    def opensandbox_settings(self) -> OpenSandbox:
        if self.opensandbox is None:
            raise ConfigError([f"backend {self.backend!r} has no [opensandbox] settings"])
        return self.opensandbox

    def image_configs(self) -> ImageConfigSource:
        """Where compose reads each image's config from, as the selected backend provides it.

        Flotilla builds no image, so an image's `Entrypoint`, `Cmd`, `WorkingDir` and `User` have
        to come from somewhere a sandbox creation can use: the built-in backend reads them from
        the registry; a backend with its own image store reads them its own way.
        """
        return backend_of(self.backend).image_configs(self.backend_settings, self)

    def plan_for(self, task: HarborTask, task_dir: Path, configs: ImageConfigSource) -> TrialPlan:
        """Resolve one task from `task_dir` into the plan `open` would run, under this deployment's shape.

        The one place a task directory becomes a trial plan: `Deployment.plan_environment`, the
        harbor adapter and `flotilla inspect` all land here, so a task that plans for one
        plans for all of them. What one run decides -- resource overrides and external mounts --
        is not folded in; `flotilla.runtime.client.with_options` applies it, both to a plan
        resolved here and inside `open`.

        Reads image configs through `configs` and nothing else remote. Pure otherwise, and
        synchronous, so a caller can plan a whole dataset before spending a sandbox on any of it.
        """
        from flotilla.compose.plan_task import AgentOverlay as TaskOverlay
        from flotilla.compose.plan_task import plan_task

        declared = {name: svc.resources for name, svc in task.project.services.items()}
        overlay = self.agent_overlay
        return plan_task(
            task,
            task_dir,
            configs=configs,
            resources=self.resources.for_services(task.name, declared),
            overlay=TaskOverlay(
                env=overlay.env,
                services=None if overlay.services is None else frozenset(overlay.services),
            ),
        )

    def platform_capabilities(self) -> Capabilities:
        """What this deployment may be asked for.

        Everything a platform either does or refuses is assumed available, because asking and
        being refused is a better error than a report that was accurate last month. The values
        that cannot work that way are the `[platform]` facts: numbers a request has to be built
        around, where a wrong value misbehaves later instead of refusing now.
        """
        facts = self.platform
        caps = Capabilities(
            max_label_value_len=facts.max_label_value_len,
            list_visibility_s=facts.list_visibility_s,
            max_ttl_seconds=facts.max_ttl_s,
            link=True,
            link_udp=True,
            link_max_members=facts.link_max_members,
            inbound_isolation=True,
            external_forms=frozenset({"none", "any", "allowlist"}),
            implicit_egress=facts.implicit_egress,
            shared_volume=True,
            privileged_runtime=True,
            devices=frozenset(DEVICES),
            cluster_dns=facts.cluster_dns,
            sandbox_ingress=True,
            readonly_rootfs=True,
            native_tmpfs=True,
            shm_size=True,
        )
        return backend_of(self.backend).capabilities(self.backend_settings, self, caps)

    def management_capabilities(self) -> Capabilities:
        """A bounded management client, NOT a capability report usable by normal tasks."""
        return Capabilities(
            max_label_value_len=63,
            list_visibility_s=self.platform.list_visibility_s,
            max_ttl_seconds=None,
            link=False,
            link_udp=False,
            link_max_members=1,
            inbound_isolation=False,
            external_forms=frozenset(),
            implicit_egress=(),
            shared_volume=False,
            privileged_runtime=False,
            devices=frozenset(),
        )

    def probe_settings(self) -> ProbeSettings:

        if not self.probe.image:
            raise ConfigError(["probe.image must be a pinned image reference"])
        return ProbeSettings(
            **self.probe.model_dump(exclude={"external_targets"}),
            external_targets=tuple(ExternalTarget(**t.model_dump()) for t in self.probe.external_targets),
            share_release=self.share.release,
            endpoint=self.backend_settings.endpoint,
            create_timeout_s=self.timeouts.create,
            ttl_s=self.reaper.trial_ttl,
            anchor_ttl_s=self.reaper.anchor_ttl,
            list_visibility_s=self.platform.list_visibility_s,
            test_external_any=self.network.external == "any",
        )

    def filesystem_settings(self) -> FilesystemSettings:
        return FilesystemSettings(self.opensandbox_settings().filesystem_protocol)

    def credential(self, environ: Mapping[str, str] | None = None) -> str:
        """Read the platform credential from the environment; the error names only the variable."""
        env = os.environ if environ is None else environ
        name = self.backend_settings.credential_env
        value = env.get(name, "")
        if not value:
            raise ConfigError([f"environment variable {name} is not set (platform credential)"])
        return value

    def build_platform(
        self, *, clock: Clock, caps: Capabilities, command_gate: Callable[[], Awaitable[None]] | None = None
    ) -> Platform:
        """Construct the selected backend's platform client; the caller owns it and calls `aclose()`."""
        return backend_of(self.backend).build(
            self.backend_settings, self, clock=clock, credential=self.credential(), caps=caps, command_gate=command_gate
        )

    def check_isolation(self, evidence: IsolationEvidence) -> None:
        """What `flotilla probe` measured, against what this deployment accepts missing.

        This runs where the probe runs, not at client start: the evidence is values in memory, and
        a client in another process has no way to re-derive them. So isolation is a step an
        operator takes against a deployment, and its result is this call's exit status.
        """
        problems: list[str] = []
        gaps: set[str] = set(evidence.gaps())
        accepted: set[str] = set(self.security.accept_insecure)
        for name in sorted(gaps - accepted):
            problems.append(
                f"deployment did not demonstrate isolation property {name} "
                f"({getattr(evidence, name).observed or 'not measured'}); "
                "accept it explicitly in security.accept_insecure to run anyway"
            )
        for name in sorted(accepted - gaps):
            logging.getLogger(__name__).warning("Unused security waiver: %s", name)
        if not evidence.cleanup.held:
            problems.append(f"probe could not confirm cleanup: {evidence.cleanup.observed or 'not measured'}")

        form = self.network.policy().mode
        if form != "none" and form not in evidence.external_forms:
            problems.append(
                f"network.external form {form} was not exercised; probe observed {sorted(evidence.external_forms)}"
            )

        if problems:
            raise ConfigError(problems)

    def anchor_settings(self, *, runtime: bool = False) -> AnchorSettings:
        """The anchor a client keeps while it runs (`runtime=True`), or the bare temporary one.

        `flotilla probe`, `flotilla gc` and `Deployment.management_anchor()` start their own and pass nothing.
        """
        if not self.reaper.anchor_image:
            raise ConfigError(["reaper.anchor_image is not set"])
        settings = AnchorSettings(
            image=self.reaper.anchor_image,
            ttl_s=self.reaper.anchor_ttl,
            renew_interval_s=self.reaper.renew_interval,
            grace_s=self.reaper.grace,
            external=self.prepare.management_network.policy() if runtime else ExternalPolicy(mode="none"),
            management_mounts=self.prepare.management_mounts if runtime else (),
            management_env=dict(self.prepare.management_env) if runtime else {},
            profile=self.prepare.management_profile if runtime else "default",
            inputs=tuple(sorted(self.inputs)),
            concurrency=self.limits.anchor_concurrency,
        )
        if runtime and self.prepare.management_resources is not None:
            settings = replace(settings, resources=Resources(**self.prepare.management_resources.model_dump()))
        return settings

    def reaper_settings(self) -> ReaperSettings:
        return ReaperSettings(
            create_rate=self.limits.create_rate,
            create_concurrency=self.limits.create_concurrency,
            create_request_timeout_s=self.timeouts.create_request,
            close_timeout_s=self.timeouts.close,
        )

    def trial_settings(self) -> TrialSettings:
        t = self.timeouts
        return TrialSettings(
            share_release=self.share.release,
            external=self.network.policy(),
            ttl_s=self.reaper.trial_ttl,
            create_timeout_s=t.create,
            pending_timeout_s=t.pending,
            address_timeout_s=t.address,
            wire_timeout_s=t.wire,
            hosts_timeout_s=t.hosts,
            upload_timeout_s=t.upload,
            scratch_dir=self.transfer.scratch_dir,
            prepare_timeout_s=t.prepare,
            start_max_s=t.start_max,
            process_poll_s=self.process.poll_interval,
        )

    def monitor_settings(self) -> MonitorSettings:
        # Renewal timing is clamped to the TTL cap once, in the Monitor.
        return MonitorSettings(
            check_timeout_s=self.runtime.check_timeout_s,
            ttl_s=self.reaper.trial_ttl,
            renew_before_s=self.reaper.renew_before_s,
            renew_margin_s=self.reaper.renew_margin_s,
        )

    def network_settings(self) -> NetworkSettings:
        n = self.opensandbox_settings().network
        return NetworkSettings(
            sandbox_cidrs=n.sandbox_cidrs,
            platform_cidrs=n.platform_cidrs,
            max_rules=n.max_rules,
            link=n.link,
            ingress=n.ingress,
        )

    def storage_settings(self) -> StorageSettings:
        return self.storage.settings()

    def input_settings(self) -> dict[str, StorageSettings]:
        return {name: root.settings() for name, root in self.inputs.items()}

    def storage_settings_for(self, root: str | None) -> StorageSettings:
        """Settings of the work root (`None`/`"work"`) or of a named read-only input root."""
        if root is None or root == WORK_ROOT:
            return self.storage.settings()
        if root not in self.inputs:
            raise ConfigError([f"no [inputs.{root}] storage root is configured"])
        return self.inputs[root].settings()

    def execd_settings(self) -> ExecdSettings:
        e = self.opensandbox_settings().execd
        return ExecdSettings(
            protocol=e.protocol,
            output_limit_bytes=self.runtime.exec_output_limit_bytes,
            confirm_timeout_s=self.runtime.cancel_confirm_timeout_s,
        )


def platform_key(value: str, storage: StorageSettings) -> str:
    """Map an explicit host path or PVC identity to a storage key; never guess a mount prefix."""
    if storage.volumes == "host":
        if value.startswith("pvc:"):
            raise ValueError("host storage requires an explicit host path, not a PVC identity")
        if not value.startswith("/"):
            key = value
        elif not storage.host_path.startswith("/"):
            raise ValueError(
                "storage host path is a platform identifier, not a filesystem path; use a relative platform root"
            )
        else:
            root, path = PurePosixPath(storage.host_path, storage.root_subpath), PurePosixPath(value)
            if str(path) != value or ".." in path.parts:
                raise ValueError("noncanonical platform root")
            try:
                key = str(path.relative_to(root))
            except ValueError as exc:
                raise ValueError("platform root is outside configured host storage") from exc
    elif value.startswith("pvc:"):
        prefix = f"pvc:{storage.claim_name}/" + (storage.root_subpath + "/" if storage.root_subpath else "")
        if not value.startswith(prefix):
            raise ValueError("platform root is outside configured PVC storage")
        key = value[len(prefix) :]
    else:
        raise ValueError("PVC storage requires an explicit pvc:<claim>/<subpath>/... platform root")
    key = relative_path(key)
    if key.split("/")[0] in RESERVED:
        raise ValueError("a platform root cannot overlap runtime or shared-tools storage")
    return key


_BACKEND_NAME = re.compile(r"[a-z][a-z0-9_-]*")

#: The in-tree backend table: registering a backend means adding it here.
BACKENDS: dict[str, Backend[Any]] = {BUILTIN: OpenSandboxBackend()}


def backend_of(name: str) -> Backend[Any]:
    """Look a backend up in `BACKENDS`, the whole discovery mechanism."""
    if not _BACKEND_NAME.fullmatch(name):
        raise ValueError(f"backend must match [a-z][a-z0-9_-]*: {name!r}")
    if (found := BACKENDS.get(name)) is None:
        raise ValueError(f"unknown backend {name!r}; in-tree: {', '.join(sorted(BACKENDS))}")
    return found


__all__ = [
    "BACKENDS",
    "AgentOverlay",
    "AgentRuntime",
    "ConfigError",
    "Limits",
    "Network",
    "OpenSandbox",
    "OpenSandboxBackend",
    "OpenSandboxExecd",
    "OpenSandboxNetwork",
    "PlatformConfig",
    "PlatformFacts",
    "Prepare",
    "Probe",
    "ProbeTarget",
    "Process",
    "Reaper",
    "Registry",
    "Resource",
    "ResourceDefaults",
    "Runtime",
    "RuntimeLayerBinding",
    "Security",
    "Share",
    "Storage",
    "TaskResources",
    "Timeouts",
    "Transfer",
    "backend_of",
    "platform_key",
]
