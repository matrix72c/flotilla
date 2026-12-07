"""The Docker backend: checks, capabilities, image configs, and the platform factory."""

from __future__ import annotations

import posixpath
from dataclasses import replace
from typing import TYPE_CHECKING

from flotilla.backends import Pacing
from flotilla.platform.base import DEVICES, SECURITY_OPTIONS, WORK_ROOT, Capabilities, Clock, Platform
from flotilla.platform.docker.images import LocalImages
from flotilla.platform.docker.platform import build
from flotilla.platform.docker.settings import DockerSettings
from flotilla.platform.toolkit import TRANSFER_LIMIT_BYTES

if TYPE_CHECKING:
    from flotilla.backends import BackendSettings
    from flotilla.compose.plan_task import ImageConfigSource
    from flotilla.config import PlatformConfig
    from flotilla.config.sections import Storage


def _root(storage: Storage) -> str:
    return posixpath.join(storage.host_path, storage.root_subpath) if storage.root_subpath else storage.host_path


class DockerBackend:
    """A local Docker daemon, configured by `[backends.docker]`. Satisfies `flotilla.backends.Backend`."""

    settings_model: type[BackendSettings] = DockerSettings

    def check(self, settings: DockerSettings, cfg: PlatformConfig) -> list[str]:
        problems = []
        for name, storage in [("storage", cfg.storage), *((f"inputs.{n}", s) for n, s in sorted(cfg.inputs.items()))]:
            if storage.volumes != "host":
                problems.append(f"{name}.volumes must be host: docker bind-mounts directories of the Docker host")
            elif not posixpath.isabs(storage.host_path):
                problems.append(f"{name}.host_path must be an absolute path on the Docker host")
        return problems

    def capabilities(self, settings: DockerSettings, cfg: PlatformConfig, caps: Capabilities) -> Capabilities:
        """What `create`, `connect` and `set_egress` map onto Docker. Not offered: an egress allowlist (Docker has
        none), tmpfs mounts and a read-only root (the archive API writes beneath a tmpfs and refuses a read-only
        root, so files could not be put there), a tty or open stdin (the main process is a background exec), and
        restarting a main process."""
        return replace(
            caps,
            link=True,
            link_udp=True,
            external_forms=frozenset({"none", "any"}),
            shared_volume=True,
            privileged=True,
            devices=frozenset(DEVICES),
            readonly_rootfs=False,
            native_tmpfs=False,
            shm_size=True,
            security=SECURITY_OPTIONS,
            non_root_image_user=True,
            hostname=True,
            memswap_limit=True,
            sysctls=True,
            dns=True,
            stop_signal=True,
            # Root's file commands (stat, list, remove, tar, chown, chmod) on files of other identities.
            file_owner_needs=frozenset({"CHOWN", "DAC_OVERRIDE", "FOWNER"}),
            max_transfer_bytes=TRANSFER_LIMIT_BYTES,
        )

    def pacing(self, settings: DockerSettings) -> Pacing:
        return settings.pacing()

    def image_configs(self, settings: DockerSettings, cfg: PlatformConfig) -> ImageConfigSource:
        return LocalImages(settings.socket)

    def build(
        self,
        settings: DockerSettings,
        cfg: PlatformConfig,
        *,
        clock: Clock,
        credential: str,
        caps: Capabilities,
        pacing: Pacing,
    ) -> Platform:
        roots = {WORK_ROOT: _root(cfg.storage), **{name: _root(s) for name, s in cfg.inputs.items()}}
        return build(
            socket=settings.socket,
            caps=caps,
            clock=clock,
            roots=roots,
            pacing=pacing,
            output_limit=cfg.runtime.exec_output_limit_bytes,
            confirm_timeout_s=cfg.runtime.cancel_confirm_timeout_s,
        )
