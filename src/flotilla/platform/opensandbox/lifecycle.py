"""OpenSandbox lifecycle: the control-plane client, normalized instance state, and the backend's `Lifecycle` part."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlencode

from flotilla.platform.base import (
    Clock,
    ErrorCategory,
    FilesystemState,
    FlotillaError,
    InstanceHandle,
    InstanceSpec,
    InstanceState,
    InstanceStatus,
)
from flotilla.platform.opensandbox.base import (
    DEVICE_EXTENSIONS,
    EXECD_TOKEN_ENV,
    _filesystem_matches,
    _label_key,
    _State,
    _Unit,
)
from flotilla.platform.opensandbox.filesystem import parse_effective, parse_security
from flotilla.platform.opensandbox.http import Http
from flotilla.platform.opensandbox.network import compile_policy
from flotilla.platform.opensandbox.storage import compile_volumes

PAGE_SIZE = 100  # 10-api-usage.md §4 (batch filtering / pagination): the maximum pageSize
MESSAGE_LIMIT = 500  # platform diagnostics are kept to one bounded line in error messages
MAX_PAGES = 10_000  # fail if paging does not converge instead of looping forever
LIST_AT_ONCE = 4  # listings in flight; the rest wait in line
LIST_FAILURES = 3  # consecutive failed listings after which listing pauses
LIST_PAUSE_S = (30.0, 300.0)  # pause after the first such run of failures, and the longest pause

_STATUS = {
    "Pending": InstanceStatus.PENDING,
    "Running": InstanceStatus.RUNNING,
    "Stopping": InstanceStatus.TERMINAL,
    "Terminated": InstanceStatus.TERMINAL,
    "Failed": InstanceStatus.TERMINAL,
}


def sandbox_path(iid: str) -> str:
    return f"/sandboxes/{quote(iid, safe='')}"


def parse_state(item: Mapping[str, Any]) -> InstanceState:
    """`Sandbox` object -> `InstanceState`."""
    status = item.get("status") or {}
    native = str(status.get("state") or "")
    reason = status.get("reason")
    reason = reason if reason in {"Started", "OOMKilled", "Completed", "Error", "DeadlineExceeded"} else None
    native = native if native in _STATUS else "Unknown"
    expires = item.get("expiresAt")
    metadata = item.get("metadata") or {}
    return InstanceState(
        iid=str(item["id"]),
        status=_STATUS.get(native, InstanceStatus.UNKNOWN),
        expires_at=_parse_time(expires) if expires else None,
        labels={str(k): str(v) for k, v in metadata.items()},
        reason=f"{native}: {reason}" if reason else (native or None),
        message=_message(metadata.get("failureReason") or item.get("pendingReason")),
        filesystem=parse_effective(item),
        security=parse_security(item),
        internal_address=pod_ip(item),
    )


def pod_ip(item: Mapping[str, Any]) -> str | None:
    """`podIP` of the Sandbox object: the address of the sandbox's default-route interface, present once it runs."""
    value = item.get("podIP")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _message(value: object) -> str | None:
    """Platform diagnostic (`metadata.failureReason`, else `pendingReason`) as one bounded line, or `None`."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return (text if len(text) <= MESSAGE_LIMIT else text[: MESSAGE_LIMIT - 3] + "...") or None


def metadata_filter(labels: Mapping[str, str]) -> str:
    """Multiple conditions go in one `metadata` param: `k1=v1&k2=v2` is the whole value, encoded again by httpx."""
    return urlencode(sorted(labels.items()))


class _ListingGate:
    """Few listings at a time, and a pause once the platform keeps failing them.

    A listing can hold its connection for a long time before failing. Cleanups retry a listing for every uncertain
    create; without a limit they take the whole control pool, and create, get and renew wait behind them.
    """

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._slots = asyncio.Semaphore(LIST_AT_ONCE)
        self._failures = 0
        self._pause_s = LIST_PAUSE_S[0]
        self._paused_until = 0.0

    async def run[T](self, listing: Callable[[], Awaitable[T]]) -> T:
        async with self._slots:
            while (left := self._paused_until - self._clock.monotonic()) > 0:
                await self._clock.sleep(left)
            try:
                listed = await listing()
            except FlotillaError as exc:
                if exc.retryable:
                    self._failures += 1
                    if self._failures >= LIST_FAILURES:
                        self._paused_until = self._clock.monotonic() + self._pause_s
                        self._pause_s = min(self._pause_s * 2, LIST_PAUSE_S[1])
                raise
            self._failures, self._pause_s = 0, LIST_PAUSE_S[0]
            return listed


class SandboxApi:
    """The platform's control-plane HTTP requests: sandboxes and their network policies."""

    def __init__(self, http: Http) -> None:
        self._http = http
        self._listing = _ListingGate(http.clock)
        self.probe_token_disclosure: dict[str, bool] = {}

    async def create(self, body: Mapping[str, Any], *, timeout: float | None) -> str:
        """`POST /sandboxes`, returning the instance ID. Not retried (create is not idempotent)."""
        result = await self._http.request("POST", "/sandboxes", idempotent=False, json=body, timeout=timeout)
        if not isinstance(result, dict) or not result.get("id"):
            raise FlotillaError(
                # Field name only: the create response echoes `env` (incl. the execd token); keep it out of logs.
                "create response is missing an instance ID",
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            )
        if "flotilla/probe" in (body.get("metadata") or {}):
            import json

            # Do not retain a token or complete response, only the observation.
            token = (body.get("env") or {}).get("EXECD_ACCESS_TOKEN", "")
            self.probe_token_disclosure[str(result["id"])] = bool(token and token in json.dumps(result))
        return str(result["id"])

    async def get(self, iid: str) -> InstanceState:
        result = await self._http.request("GET", sandbox_path(iid), idempotent=True)
        return parse_state(result)

    async def delete(self, iid: str) -> None:
        """Delete; a missing instance counts as success."""
        try:
            await self._http.request("DELETE", sandbox_path(iid), idempotent=True)
        except FlotillaError as exc:
            if exc.category is not ErrorCategory.NOT_FOUND:
                raise

    async def list(self, labels: Mapping[str, str]) -> list[InstanceState]:
        """Filter by labels, paging to fetch all, through `_ListingGate`."""
        params: dict[str, str | int] = {"pageSize": PAGE_SIZE}
        if labels:
            params["metadata"] = metadata_filter(labels)

        async def pages() -> list[InstanceState]:
            out: list[InstanceState] = []
            for page in range(1, MAX_PAGES + 1):
                params["page"] = page
                result = await self._http.request("GET", "/sandboxes", idempotent=True, params=params)
                out.extend(parse_state(item) for item in result.get("items") or [])
                if not (result.get("pagination") or {}).get("hasNextPage"):
                    return _dedupe(out)
            raise FlotillaError(
                "instance listing exceeded the page limit",
                category=ErrorCategory.TRANSIENT,
                retryable=True,
            )

        return await self._listing.run(pages)

    async def renew(self, iid: str, expires_at: datetime) -> None:
        body = {"expiresAt": expires_at.isoformat().replace("+00:00", "Z")}
        await self._http.request("POST", f"{sandbox_path(iid)}/renew-expiration", idempotent=True, json=body)

    async def put_policy(
        self, iid: str, policy: Mapping[str, Any], *, headers: Mapping[str, str] | None = None
    ) -> None:
        """`PUT /sandboxes/{id}/networkpolicy` replaces the whole policy; idempotent."""
        await self._http.request(
            "PUT", f"{sandbox_path(iid)}/networkpolicy", idempotent=True, json=policy, headers=headers
        )


def _dedupe(states: list[InstanceState]) -> list[InstanceState]:
    """Instances added/removed while paging may appear twice; dedupe by iid, keeping the later one."""
    by_id = {s.iid: s for s in states}
    return list(by_id.values())


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class Lifecycle(_State):
    """Instances as the core sees them: created, found, renewed and deleted by `SandboxApi`, with local bookkeeping."""

    async def create(self, spec: InstanceSpec) -> InstanceHandle:
        # Filesystem/device compatibility is decided by admission (core/admission.py) before the
        # create request is sent; the platform only reports what the backend itself rejects.
        return await self._create(spec)

    async def probe_create(self, spec: InstanceSpec) -> InstanceHandle:
        """Management-only pending operation, without manufacturing capability evidence."""
        from flotilla.models.filesystem import validate_mounts
        from flotilla.platform.opensandbox.filesystem import INTERNAL_LIMITS

        if "flotilla/probe" not in spec.labels:
            raise ValueError("probe_create requires a probe run label")
        options = spec.readonly_rootfs or spec.tmpfs_mounts or spec.shm_size_bytes is not None
        if options and (self._filesystem.protocol != "sandbox-system-v1" or spec.privileged):
            raise ValueError("filesystem probe not applicable to this protocol/runtime combination")
        validate_mounts(
            spec.tmpfs_mounts,
            tuple(v.mount_path for v in spec.mounts),
            limits=INTERNAL_LIMITS,
            memory=spec.resources.memory,
            shm_size_bytes=spec.shm_size_bytes,
        )
        return await self._create(spec)

    async def probe_ready(self, handle: InstanceHandle) -> None:
        """Wait for the configured execd endpoint, not just platform Running."""
        execd = await self._execd_of(handle.iid)
        await execd.ready()  # an exhausted readiness budget is an error, not readiness evidence

    async def _create(self, spec: InstanceSpec) -> InstanceHandle:
        unit = _Unit(
            external=spec.external,
            token=secrets.token_urlsafe(32),
            filesystem=FilesystemState(
                spec.readonly_rootfs,
                tuple(sorted(spec.tmpfs_mounts, key=lambda m: m.mount_path)),
                spec.shm_size_bytes,
            ),
            security=replace(spec.security, group_add=tuple(sorted(spec.security.group_add))),
        )
        body = self._create_body(spec, unit.token)
        body["metadata"] = {**spec.labels, "flotilla/create-id": secrets.token_hex(8)}
        key = _label_key(body["metadata"])
        self._pending[key] = unit  # record first: recover by labels if the response is lost
        try:
            iid = await self._api.create(body, timeout=self._create_timeout_s)
        except FlotillaError as exc:
            if exc.category is not ErrorCategory.TRANSIENT:
                self._pending.pop(key, None)  # platform explicitly rejected: no instance, nothing to reconcile
            raise
        self._units[iid] = self._pending.pop(key, unit)
        return InstanceHandle(iid=iid, mount_ownership_declared=self._declares_ownership(spec))

    def _declares_ownership(self, spec: InstanceSpec) -> bool:
        """Whether create declares mount point ownership for this instance: by instance class."""
        return ("privileged" if spec.privileged else "ordinary") in self._volume_ownership

    def forget_creates(self, labels: Mapping[str, str]) -> None:
        query = _label_key(labels)
        for key in tuple(self._pending):
            if query <= key:
                del self._pending[key]

    async def get(self, iid: str) -> InstanceState:
        state = await self._api.get(iid)
        self._remember(state)
        # The caller has adopted the ID before readiness checks. A mismatch cannot
        # turn a successful POST into an untracked, leaked instance.
        unit = self._units.get(iid)
        if (
            self._filesystem.protocol == "sandbox-system-v1"
            and unit
            and state.status is InstanceStatus.RUNNING
            and not _filesystem_matches(state.filesystem, unit.filesystem)
        ):
            raise FlotillaError(
                "effective filesystem configuration is missing or differs from the requested configuration",
                category=ErrorCategory.INVALID,
                retryable=False,
            )
        if (
            self._filesystem.protocol == "sandbox-system-v1"
            and unit
            and unit.security.declared
            and state.status is InstanceStatus.RUNNING
            and state.security != unit.security
        ):
            raise FlotillaError(
                "effective container security options are missing or differ from the requested options",
                category=ErrorCategory.INVALID,
                retryable=False,
            )
        return state

    async def delete(self, iid: str) -> None:
        await self._api.delete(iid)
        self._forget(iid)

    async def list(self, labels: Mapping[str, str]) -> list[InstanceState]:
        states = await self._api.list(labels)
        for state in states:
            self._remember(state)
        return states

    async def renew(self, iid: str, expires_at: datetime) -> None:
        await self._api.renew(iid, expires_at)

    async def aclose(self) -> None:
        """Close the shared HTTP clients (called by whoever built the platform when done)."""
        try:
            if self._close is not None:
                await self._close()
        finally:
            self._pending.clear()
            self._units.clear()
            self._addresses.clear()
            self._ready.clear()

    def _create_body(self, spec: InstanceSpec, token: str) -> dict[str, Any]:
        """Create request: `env` holds only the execd token (workload env per exec); always has `networkPolicy`."""
        extensions = dict(self._extensions)
        if spec.privileged:
            extensions.update(self._privileged_extensions)
        if spec.group is not None and self._group_extension is not None:
            extensions[self._group_extension] = spec.group
        extensions.update(self._filesystem.extensions(spec))
        extensions.update({DEVICE_EXTENSIONS[device]: "true" for device in sorted(spec.devices)})
        ownership = self._declares_ownership(spec)
        resources = {"cpu": spec.resources.cpu, "memory": spec.resources.memory}
        body: dict[str, Any] = {
            **self._create_fields,
            "image": {"uri": spec.image},
            "entrypoint": list(spec.entrypoint),
            "metadata": dict(spec.labels),
            "timeout": spec.timeout_seconds,
            "resourceLimits": resources,
            "resourceRequests": dict(resources),
            "volumes": compile_volumes(spec.mounts, self._storage, self._inputs, ownership=ownership),
            "networkPolicy": compile_policy(spec.external, [], self._settings),
            "env": {EXECD_TOKEN_ENV: token},
            **self._filesystem.compile(spec),
        }
        if extensions:
            body["extensions"] = extensions
        return body
