"""The network boundary of a backend: addresses and intra-group linking."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from flotilla.models.platform import InstanceHandle, Topology


@runtime_checkable
class Network(Protocol):
    """Addresses and intra-group linking. See `docs/Writing_a_Backend.md` for the contract."""

    async def internal_address(self, handle: InstanceHandle) -> str: ...

    async def link(
        self,
        members: Mapping[str, InstanceHandle],
        topology: Topology,
        isolated: bool = False,
    ) -> None:
        """Idempotently apply the topology with each member's original egress, or no external egress if isolated."""
        ...
