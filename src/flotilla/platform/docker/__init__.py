"""The Docker backend: one container per instance on a local Docker daemon (`docs/backends/docker.md`)."""

from __future__ import annotations

from flotilla.platform.docker.images import LocalImages
from flotilla.platform.docker.platform import DockerPlatform, build
from flotilla.platform.docker.settings import DockerSettings

__all__ = ["DockerPlatform", "DockerSettings", "LocalImages", "build"]
