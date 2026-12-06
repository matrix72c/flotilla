"""The network boundary of a backend (addresses, intra-group linking) and validation of declared egress exceptions."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable, Mapping
from typing import Protocol, runtime_checkable

from flotilla.models.platform import InstanceHandle, Topology

_DNS_EGRESS = re.compile(r"(?P<ip>\[[0-9a-fA-F:]+\]|[0-9.]+):53/(?P<protocols>tcp|udp|tcp,udp|udp,tcp)")


def cluster_dns_address(value: str) -> str:
    """Require a concrete resolver IP, not a hostname, subnet, or catch-all address."""
    address = ipaddress.ip_address(value)
    if address.is_unspecified or address.is_multicast:
        raise ValueError("cluster_dns must contain concrete unicast resolver addresses")
    return str(address)


def non_dns_egress(implicit: Iterable[str], cluster_dns: Iterable[str]) -> tuple[str, ...]:
    """Only exact declared resolver IPs on TCP/UDP 53 qualify; unknown syntax fails closed."""
    resolvers = {cluster_dns_address(value) for value in cluster_dns}
    rejected = []
    for entry in implicit:
        match = _DNS_EGRESS.fullmatch(entry)
        if match is not None:
            try:
                address = cluster_dns_address(match["ip"].strip("[]"))
            except ValueError:
                pass
            else:
                if address in resolvers:
                    continue
        rejected.append(entry)
    return tuple(rejected)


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
