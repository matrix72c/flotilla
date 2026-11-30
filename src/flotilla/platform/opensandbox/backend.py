"""The built-in OpenSandbox backend: checks, capabilities, image configs, and the platform factory."""

from __future__ import annotations

import ipaddress
from dataclasses import replace
from typing import TYPE_CHECKING

from flotilla.platform.base import Capabilities, Clock, Platform
from flotilla.platform.opensandbox import build as build_opensandbox
from flotilla.platform.opensandbox.filesystem import FilesystemSettings
from flotilla.platform.opensandbox.settings import OpenSandbox
from flotilla.registry import ImageConfigs

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from flotilla.backends import BackendSettings
    from flotilla.compose.plan_task import ImageConfigSource
    from flotilla.config import PlatformConfig


class OpenSandboxBackend:
    """The built-in backend, configured by `[opensandbox]`. Satisfies `flotilla.backends.Backend`."""

    settings_model: type[BackendSettings] = OpenSandbox

    def check(self, settings: OpenSandbox, cfg: PlatformConfig) -> list[str]:
        problems = []
        if cfg.prepare.management_profile == "management" and not settings.management_extensions:
            problems.append("prepare.management_profile = management requires opensandbox.management_extensions")
        net = settings.network
        external = cfg.network.external
        if net.ingress == "sandbox" and net.link != "sandbox":
            problems.append("ingress = sandbox requires link = sandbox")
        narrow = () if external == "any" else external
        if net.link == "cidr" and not net.sandbox_cidrs:
            problems.append("opensandbox.network.link = cidr requires sandbox_cidrs")
        if net.link == "sandbox" and external == "any":
            problems.append("link = sandbox supports only external = [] or an allowlist, not external = any")
        if net.link == "cidr" and external == "any" and not net.platform_cidrs:
            problems.append("network.external = any requires opensandbox.network.platform_cidrs")
        if net.link == "cidr" and any(_is_cidr(target) for target in narrow) and not net.sandbox_cidrs:
            problems.append("network.external with CIDRs requires opensandbox.network.sandbox_cidrs")
        return problems

    def capabilities(self, settings: OpenSandbox, cfg: PlatformConfig, caps: Capabilities) -> Capabilities:
        caps = replace(caps, sandbox_ingress=caps.sandbox_ingress and settings.network.ingress == "sandbox")
        caps = FilesystemSettings(settings.filesystem_protocol).capabilities(caps)
        # The platform contract refuses tmpfsMounts under the kata and sysbox runtimes, and this
        # table's runtimeClassName is the runtime every non-privileged instance gets.
        runtime = str(settings.extensions.get("runtimeClassName", "")).lower()
        family = runtime.replace("/", "-").partition("-")[0]
        if family in ("kata", "sysbox"):
            caps = replace(caps, native_tmpfs=False)
        return caps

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
        command_gate: Callable[[], Awaitable[None]] | None = None,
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
            command_gate=command_gate,
            extensions=settings.extensions,
            create_fields=settings.create_fields,
            group_extension=settings.group_extension,
            volume_ownership=settings.volume_ownership,
            privileged_extensions=settings.privileged_extensions,
            management_extensions=settings.management_extensions,
            create_timeout_s=cfg.timeouts.create_request,
            max_connections=settings.max_connections,
        )


def _is_cidr(target: str) -> bool:
    try:
        ipaddress.ip_network(target, strict=False)
    except ValueError:
        return False
    return True
