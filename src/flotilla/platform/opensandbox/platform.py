"""OpenSandbox implementation of the internal Platform protocol."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal
from urllib.parse import quote

import httpx

from flotilla.backends import DEFAULT_PACING, Pacing
from flotilla.platform.base import Capabilities, Clock
from flotilla.platform.opensandbox.base import (
    API_VERSION,
    CREDENTIAL_HEADER,
    DEFAULT_MAX_CONNECTIONS,
    DEFAULT_TIMEOUT,
    DEVICE_EXTENSIONS,
    EXECD_PORT,
    MANAGED_CREATE_FIELDS,
    _Unit,
)
from flotilla.platform.opensandbox.execd import ExecdSettings
from flotilla.platform.opensandbox.execution import Execution
from flotilla.platform.opensandbox.files import Files
from flotilla.platform.opensandbox.filesystem import (
    SECURITY_EXTENSIONS,
    SHM_SIZE_EXTENSION,
    UPSTREAM_FILESYSTEM,
    FilesystemSettings,
)
from flotilla.platform.opensandbox.http import DEFAULT_RETRY, Http, RetryPolicy
from flotilla.platform.opensandbox.lifecycle import Lifecycle, SandboxApi
from flotilla.platform.opensandbox.main import MainProcesses
from flotilla.platform.opensandbox.network import Network, NetworkSettings
from flotilla.platform.opensandbox.pacing import Gated
from flotilla.platform.opensandbox.storage import StorageSettings


class OpenSandboxPlatform(Lifecycle, MainProcesses, Execution, Files, Network):
    """OpenSandbox backend: the `Lifecycle`, `Execution`, `Files` and `Network` parts over one shared state."""

    def __init__(
        self,
        api: SandboxApi,
        execd_http: Callable[[str], Http],
        *,
        settings: NetworkSettings,
        storage: StorageSettings,
        caps: Capabilities,
        inputs: Mapping[str, StorageSettings] | None = None,
        filesystem: FilesystemSettings = UPSTREAM_FILESYSTEM,
        execd: ExecdSettings | None = None,
        workload_http: Callable[[str], Http] | None = None,
        clock: Clock,
        pacing: Pacing = DEFAULT_PACING,
        extensions: Mapping[str, Any] | None = None,
        privileged_extensions: Mapping[str, Any] | None = None,
        create_fields: Mapping[str, Any] | None = None,
        group_extension: str | None = None,
        volume_ownership: tuple[Literal["ordinary", "privileged"], ...] = (),
        create_timeout_s: float | None = None,
        close: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        clash = sorted(MANAGED_CREATE_FIELDS & set(create_fields or {}))
        if clash:
            raise ValueError(f"create_fields cannot override create fields managed by flotilla: {clash}")
        extension_sets = (extensions or {}, privileged_extensions or {})
        if group_extension is not None and any(group_extension in values for values in extension_sets):
            raise ValueError(
                f"extensions cannot set the placement group key {group_extension!r}: flotilla writes it per trial"
            )
        if clash := sorted({key for key in DEVICE_EXTENSIONS.values() if any(key in v for v in extension_sets)}):
            raise ValueError(f"extensions cannot set {clash}: flotilla writes them per instance from Compose devices")
        if clash := sorted(set(SECURITY_EXTENSIONS.values()) & {key for v in extension_sets for key in v}):
            raise ValueError(
                f"extensions cannot set {clash}: flotilla writes them per instance from Compose security options"
            )
        if any(SHM_SIZE_EXTENSION in values for values in extension_sets):
            raise ValueError(
                f"extensions cannot set {SHM_SIZE_EXTENSION!r}: flotilla writes it per instance from Compose shm_size"
            )
        self.caps = filesystem.capabilities(caps)
        self._filesystem = filesystem
        self._api = api
        self._execd_http = execd_http
        self._workload_http = workload_http or execd_http
        self._create_gate = Gated(clock, pacing.create.rate, pacing.create.concurrency)
        self._delete_gate = Gated(clock, None, pacing.reap.concurrency)
        self._command_gate = Gated(clock, pacing.exec.rate, pacing.exec.concurrency)
        self._settings = settings
        self._storage = storage
        self._inputs = dict(inputs or {})
        self._execd = execd or ExecdSettings()
        self._create_fields = dict(create_fields or {})
        self._extensions = dict(extensions or {})
        self._privileged_extensions = dict(privileged_extensions or {})
        self._group_extension = group_extension
        self._volume_ownership = volume_ownership
        self._create_timeout_s = create_timeout_s
        self._close = close
        self._units: dict[str, _Unit] = {}  # iid -> instance created by this process
        self._pending: dict[frozenset[tuple[str, str]], _Unit] = {}  # labels -> sent creates (for reconciliation)
        # iid -> internal address (fixed while alive): the platform's `podIP`, else the address read inside the sandbox
        self._addresses: dict[str, str] = {}
        self._peers: dict[str, tuple[str, ...]] = {}
        self._granted: dict[tuple[str, str, str], set[str]] = {}
        self._grant_locks: dict[tuple[str, str, str], asyncio.Lock] = {}
        self._ready: set[str] = set()  # instances whose execd has been awaited once
        self._main_pids: dict[str, str] = {}
        self._tooled: set[str] = set()
        self._tool_locks: dict[str, asyncio.Lock] = {}


def build(
    *,
    endpoint: str,
    credential: str,
    clock: Clock,
    settings: NetworkSettings,
    storage: StorageSettings,
    caps: Capabilities,
    inputs: Mapping[str, StorageSettings] | None = None,
    filesystem: FilesystemSettings = UPSTREAM_FILESYSTEM,
    execd: ExecdSettings | None = None,
    extensions: Mapping[str, Any] | None = None,
    privileged_extensions: Mapping[str, Any] | None = None,
    create_fields: Mapping[str, Any] | None = None,
    group_extension: str | None = None,
    volume_ownership: tuple[Literal["ordinary", "privileged"], ...] = (),
    transport: httpx.AsyncBaseTransport | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
    execd_port: int = EXECD_PORT,
    timeout: httpx.Timeout = DEFAULT_TIMEOUT,
    max_connections: int = DEFAULT_MAX_CONNECTIONS,
    create_request_timeout_s: float | None = None,
    pacing: Pacing = DEFAULT_PACING,
) -> OpenSandboxPlatform:
    """Assemble the default server proxy mode: control plane, maintenance commands, and long user commands each get
    their own pool; execd goes via the `/sandboxes/{id}/proxy/{port}` prefix. Call `aclose()` when done.

    `transport=None` uses httpx's default transport (real deployments); tests inject `httpx.MockTransport`.
    `max_connections` is the per-pool limit: long user commands cannot take control or maintenance connections.
    User commands never reuse a connection: the platform proxy can pin a reused connection to a backend that stopped
    answering (the request then never gets a status line), while connecting costs milliseconds next to a command's
    runtime. A fresh connection per command cannot inherit such a black hole.
    """

    def client(*, keepalive: bool = True) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=f"{endpoint.rstrip('/')}/{API_VERSION}",
            transport=transport,
            headers={CREDENTIAL_HEADER: credential},
            timeout=timeout,
            limits=(
                httpx.Limits(max_connections=max_connections)
                if keepalive
                else httpx.Limits(max_connections=max_connections, max_keepalive_connections=0)
            ),
            trust_env=False,
        )

    control_client, maintenance_client = client(), client()
    workload_client = client(keepalive=False)
    control = Http(control_client, clock, retry, slots=asyncio.Semaphore(max_connections))
    maintenance = Http(maintenance_client, clock, retry, slots=asyncio.Semaphore(max_connections))
    workload = Http(workload_client, clock, retry, slots=asyncio.Semaphore(max_connections))

    def proxied(pool: Http, iid: str) -> Http:
        return pool.with_prefix(f"/sandboxes/{quote(iid, safe='')}/proxy/{execd_port}")

    async def close() -> None:
        # Close all pools even if one transport close fails.
        await asyncio.gather(control_client.aclose(), maintenance_client.aclose(), workload_client.aclose())

    return OpenSandboxPlatform(
        SandboxApi(control),
        lambda iid: proxied(maintenance, iid),
        settings=settings,
        storage=storage,
        inputs=inputs,
        caps=caps,
        filesystem=filesystem,
        execd=execd,
        extensions=extensions,
        privileged_extensions=privileged_extensions,
        create_fields=create_fields,
        group_extension=group_extension,
        volume_ownership=volume_ownership,
        clock=clock,
        create_timeout_s=create_request_timeout_s,
        workload_http=lambda iid: proxied(workload, iid),
        pacing=pacing,
        close=close,
    )
