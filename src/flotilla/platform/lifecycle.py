"""The lifecycle boundary of a backend: creating, starting, stopping, finding, renewing and deleting instances."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Protocol, runtime_checkable

from flotilla.models.platform import InstanceHandle, InstanceSpec, InstanceState, MainState


@runtime_checkable
class Lifecycle(Protocol):
    """What the core asks of a backend about an instance's existence. See `DESIGN.md`, chapter 11."""

    async def create(self, spec: InstanceSpec) -> InstanceHandle:
        """Create an instance. Not idempotent; the core does not retry but reconciles.

        The call waits in the backend's own pacing before the request is sent, with no deadline from the core; the
        backend times out the request itself once it is sent. On error the platform may already have accepted the
        request. Backends must report "unknown whether the platform received it" (5xx, dropped connection,
        timeout) as `transient` -- only then does the core reconcile by labels to recover the instance; other
        categories are reported as "no usable instance", but release still sweeps by labels. The call may be
        cancelled while waiting or in flight (the core cancels in-flight creates when a launch is stopped).
        """
        ...

    def forget_creates(self, labels: Mapping[str, str]) -> None:
        """Drop local unresolved-create metadata after the owner confirms its scope is empty.

        Memory-only, idempotent, no remote effects. Must not be called during reconciliation.
        """
        ...

    async def get(self, iid: str) -> InstanceState: ...

    async def start(self, handle: InstanceHandle) -> None:
        """Start the main process of the spec the instance was created with (`InstanceSpec.main`). An instance
        without one needs no start; calling it is a no-op."""
        ...

    async def state(self, handle: InstanceHandle) -> MainState:
        """The main process as it stands. A record the platform lost is `gone`, not an inference left to the core;
        an instance without a main process is `running` while the instance runs."""
        ...

    async def logs(self, handle: InstanceHandle, *, nbytes: int) -> bytes:
        """The last `nbytes` of the main process's combined output."""
        ...

    async def stop(self, handle: InstanceHandle) -> None:
        """Stop the main process: `stop_signal`, then a kill after `stop_grace_s`. Returns once it is confirmed
        stopped; a stop that cannot be confirmed raises `ExecOutcomeUnknown`."""
        ...

    async def aclose(self) -> None:
        """Close transport resources owned by this platform."""
        ...

    async def delete(self, iid: str) -> None:
        """Delete; a missing instance counts as success."""
        ...

    async def list(self, labels: Mapping[str, str]) -> list[InstanceState]:
        """Filter by labels, paging internally to fetch all; only for reconciliation, reclaim, and gc."""
        ...

    async def renew(self, iid: str, expires_at: datetime) -> None: ...
