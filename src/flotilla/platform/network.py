"""The network boundary of a backend: services connected within a group, and each instance's egress."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from flotilla.models.platform import ExternalPolicy, InstanceHandle, Topology


@runtime_checkable
class Network(Protocol):
    """Connection within a group and egress out of it. See `docs/Writing_a_Backend.md` for the contract."""

    async def connect(self, members: Mapping[str, InstanceHandle], topology: Topology) -> None:
        """Make the topology true before any main process starts: members sharing a network reach each other and
        resolve its names to each other, `extra_hosts` resolve as declared, and nothing else crosses networks."""
        ...

    async def set_egress(self, handle: InstanceHandle, policy: ExternalPolicy) -> None:
        """Replace one instance's egress, narrower or wider, in effect on return; its connections are kept."""
        ...
