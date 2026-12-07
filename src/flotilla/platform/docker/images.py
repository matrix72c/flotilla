"""Image configs from the local Docker daemon: the images a Docker backend runs are the daemon's own.

Nothing is pulled: an image a task names has to be in the daemon already (pulled or built). The reference is
pinned to the image's ID, the digest of its config, which names one image forever; that is what the plan, the
run record and the container creation carry.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

import httpx

from flotilla.platform.docker.api import API_VERSION


class LocalImageError(ValueError):
    """An image the daemon does not have, or a daemon that cannot be asked."""


class LocalImages:
    """Reads each image's `Config` (`Entrypoint`, `Cmd`, `WorkingDir`, `User`, ...) from `GET /images/{name}/json`.

    Safe to share between threads; an ID is read once per reader."""

    def __init__(self, socket: str, *, transport: httpx.BaseTransport | None = None) -> None:
        self._client = httpx.Client(
            transport=transport or httpx.HTTPTransport(uds=socket),
            base_url=f"http://docker/{API_VERSION}",
            timeout=httpx.Timeout(30.0, connect=10.0),
            trust_env=False,
        )
        self._lock = threading.Lock()
        self._pins: dict[str, tuple[str, Mapping[str, Any]]] = {}

    def resolve(self, image: str) -> tuple[str, Mapping[str, Any]]:
        with self._lock:
            pinned = self._pins.get(image)
        if pinned is not None:
            return pinned
        try:
            response = self._client.get(f"/images/{quote(image.strip(), safe='/:@')}/json")
        except httpx.HTTPError as exc:
            raise LocalImageError(f"cannot ask the Docker daemon for image {image!r}: {type(exc).__name__}") from None
        if response.status_code == 404:
            raise LocalImageError(f"image {image!r} is not in the local Docker daemon; pull or build it first")
        if response.status_code != 200:
            raise LocalImageError(f"the Docker daemon answered HTTP {response.status_code} for image {image!r}")
        try:
            info = response.json()
            image_id, config = info["Id"], info.get("Config") or {}
        except (ValueError, KeyError, TypeError):
            raise LocalImageError(f"the Docker daemon gave a malformed answer for image {image!r}") from None
        if not isinstance(image_id, str) or not image_id.startswith("sha256:") or not isinstance(config, dict):
            raise LocalImageError(f"the Docker daemon gave a malformed answer for image {image!r}")
        with self._lock:
            self._pins[image] = (image_id, config)
        return image_id, config

    def close(self) -> None:
        self._client.close()
