"""The built-in OpenSandbox backend: checks, capabilities, image configs, and the platform factory."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from flotilla.backends import Pacing
from flotilla.platform.base import Capabilities, Clock, Platform
from flotilla.platform.opensandbox import build as build_opensandbox
from flotilla.platform.opensandbox.filesystem import FilesystemSettings
from flotilla.platform.opensandbox.privileged import combination_errors
from flotilla.platform.opensandbox.settings import OpenSandbox
from flotilla.registry import ImageConfigs

if TYPE_CHECKING:
    from flotilla.backends import BackendSettings
    from flotilla.compose.plan_task import ImageConfigSource
    from flotilla.config import PlatformConfig


class OpenSandboxBackend:
    """The built-in backend, configured by `[opensandbox]`. Satisfies `flotilla.backends.Backend`."""

    settings_model: type[BackendSettings] = OpenSandbox

    def check(self, settings: OpenSandbox, cfg: PlatformConfig) -> list[str]:
        net = settings.network
        if net.ingress == "sandbox" and net.link != "sandbox":
            return ["ingress = sandbox requires link = sandbox"]
        return []

    def capabilities(self, settings: OpenSandbox, cfg: PlatformConfig, caps: Capabilities) -> Capabilities:
        """What the network can express is the whole policy: a form this link mode cannot compile is not offered,
        and admission refuses a task that asks for it."""
        net = settings.network
        forms = {"none", "allowlist", "any"} if net.link == "sandbox" or net.platform_cidrs else {"none", "allowlist"}
        if net.link == "cidr" and not net.sandbox_cidrs:
            forms.discard("allowlist")
        caps = replace(caps, external_forms=frozenset(forms))
        caps = FilesystemSettings(settings.filesystem_protocol).capabilities(caps)
        return replace(caps, combination_errors=combination_errors)

    def pacing(self, settings: OpenSandbox) -> Pacing:
        return settings.pacing()

    def image_configs(self, settings: OpenSandbox, cfg: PlatformConfig) -> ImageConfigSource:
        return ImageConfigs(credentials=cfg.registry.credentials(), store=cfg.registry.config_cache)

    def build(
        self,
        settings: OpenSandbox,
        cfg: PlatformConfig,
        *,
        clock: Clock,
        credential: str,
        caps: Capabilities,
        pacing: Pacing,
    ) -> Platform:
        return build_opensandbox(
            endpoint=settings.endpoint,
            credential=credential,
            clock=clock,
            settings=cfg.network_settings(),
            storage=cfg.storage_settings(),
            inputs=cfg.input_settings(),
            caps=caps,
            execd=cfg.execd_settings(),
            filesystem=cfg.filesystem_settings(),
            pacing=pacing,
            extensions=settings.extensions,
            create_fields=settings.create_fields,
            group_extension=settings.group_extension,
            volume_ownership=settings.volume_ownership,
            privileged_extensions=settings.privileged_extensions,
            create_request_timeout_s=pacing.create.request_timeout_s,
            max_connections=settings.max_connections,
        )
