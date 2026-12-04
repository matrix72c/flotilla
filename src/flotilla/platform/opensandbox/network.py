"""The OpenSandbox network part: explicit peer and external policies compiled, addresses found, links replaced."""

from __future__ import annotations

import asyncio
import ipaddress
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from flotilla.platform.base import ErrorCategory, ExternalPolicy, FlotillaError, InstanceHandle, Topology
from flotilla.platform.opensandbox import address
from flotilla.platform.opensandbox.base import EXECD_TOKEN_HEADER, _State

IPNet = ipaddress.IPv4Network | ipaddress.IPv6Network


@dataclass(frozen=True)
class NetworkSettings:
    """Deployment config `[opensandbox.network]`; validated at the config layer (`config.py` and the backend check)."""

    sandbox_cidrs: tuple[str, ...] = ()  # platform sandbox address ranges for cidr mode
    platform_cidrs: tuple[str, ...] = ()  # platform infrastructure (nodes, service ranges, metadata addresses, etc.)
    max_rules: int = 4096  # OPENSANDBOX_EGRESS_MAX_RULES
    link: Literal["cidr", "sandbox"] = "cidr"
    ingress: Literal["deployment", "sandbox"] = "deployment"


def compile_policy(
    external: ExternalPolicy,
    peers: Iterable[str],
    settings: NetworkSettings,
) -> dict[str, Any]:
    """Compile the full `networkPolicy`. `peers` are peer IPs (cidr) or raw instance IDs (sandbox), empty at create.

    Raises `invalid` when the rule count exceeds `max_rules` (at compile time, without sending a request).
    """
    peers = tuple(sorted(set(peers)))
    policy: dict[str, Any]
    if settings.link == "sandbox":
        if external.mode == "any":
            raise _invalid("link = sandbox does not support external = any; use an external allowlist")
        rules = [{"action": "allow", "target": _sandbox_target(p)} for p in peers]
        if external.mode == "allowlist":
            rules += _allowlist_rules(external, settings)
        policy = {"defaultAction": "deny", "egress": rules}
    elif external.mode == "any":
        peer_nets = sorted({_host_net(p) for p in peers}, key=_sort_key)
        if not settings.platform_cidrs:
            raise _invalid("external = any requires the deployment setting platform_cidrs")
        sandbox = _nets(settings.sandbox_cidrs)
        denied = _exclude(sandbox, peer_nets) + _nets(settings.platform_cidrs)
        rules = [{"action": "deny", "target": str(n)} for n in _collapse(denied)]
        policy = {"defaultAction": "allow", "egress": rules}
    else:
        peer_nets = sorted({_host_net(p) for p in peers}, key=_sort_key)
        rules = [{"action": "allow", "target": str(n)} for n in peer_nets]
        if external.mode == "allowlist":
            rules += _allowlist_rules(external, settings)
        policy = {"defaultAction": "deny", "egress": rules}
    if len(policy["egress"]) > settings.max_rules:
        raise _invalid(
            f"networkPolicy rule count {len(policy['egress'])} exceeds the deployment limit {settings.max_rules}"
        )
    if settings.ingress == "sandbox":
        # Internal-platform extension: upstream accepts only defaultAction/egress. Initially no
        # sandbox can connect; link replaces both directions using the same exact peer identities.
        # The platform defaults omitted protocol to TCP, so ANY is required for UDP isolation too.
        ingress_rule: dict[str, Any] = {"action": "deny", "from": "sandbox:any", "protocol": "ANY"}
        if peers:
            ingress_rule["except"] = [_sandbox_target(p) for p in peers]
        policy["ingress"] = {"defaultAction": "allow", "rules": [ingress_rule]}
    return policy


def _allowlist_rules(external: ExternalPolicy, settings: NetworkSettings) -> list[dict[str, str]]:
    """External allowlist. cidr mode excludes sandbox ranges; in sandbox mode IP rules only cover external addresses."""
    rules = [{"action": "allow", "target": host} for host in sorted(set(external.hosts))]
    sandbox = _nets(settings.sandbox_cidrs) if settings.link == "cidr" else []
    for cidr in sorted(set(external.cidrs)):
        net = ipaddress.ip_network(cidr, strict=False)
        if net.prefixlen == 0:
            raise _invalid(
                f"allowlist contains catch-all external {cidr}: DNS would be denied; use external = any instead"
            )
        rules += [{"action": "allow", "target": str(n)} for n in _exclude([net], sandbox)]
    return rules


def _sandbox_target(iid: str) -> str:
    # Exact targets only from real instance IDs; no group targets, wildcards, or already-prefixed strings.
    if iid in ("any", "project") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", iid):
        raise _invalid("sandbox linking requires concrete instance IDs, not group targets or IPs")
    return f"sandbox:{iid}"


def _exclude(base: Sequence[IPNet], holes: Sequence[IPNet]) -> list[IPNet]:
    """Ranges left after removing `holes` from each `base` range (only within the same family)."""
    out: list[IPNet] = []
    for net in base:
        pieces: list[IPNet] = [net]
        for hole in holes:
            if hole.version != net.version:
                continue
            nxt: list[IPNet] = []
            for p in pieces:
                if hole.supernet_of(p):  # type: ignore[arg-type]
                    continue
                if p.supernet_of(hole):  # type: ignore[arg-type]
                    nxt.extend(p.address_exclude(hole))  # type: ignore[arg-type]
                else:
                    nxt.append(p)
            pieces = nxt
        out.extend(pieces)
    return out


def _collapse(nets: Iterable[IPNet]) -> list[IPNet]:
    v4 = [n for n in nets if n.version == 4]
    v6 = [n for n in nets if n.version == 6]
    return [*ipaddress.collapse_addresses(v4), *ipaddress.collapse_addresses(v6)]


def _nets(cidrs: Iterable[str]) -> list[IPNet]:
    return [ipaddress.ip_network(c, strict=False) for c in cidrs]


def _host_net(address: str) -> IPNet:
    ip = ipaddress.ip_address(address)
    return ipaddress.ip_network(f"{ip}/{ip.max_prefixlen}")


def _sort_key(net: IPNet) -> tuple[int, int]:
    return net.version, int(net.network_address)


def _invalid(message: str) -> FlotillaError:
    return FlotillaError(message, category=ErrorCategory.INVALID, retryable=False)


class Network(_State):
    async def internal_address(self, handle: InstanceHandle) -> str:
        cached = self._addresses.get(handle.iid)
        if cached is None:
            # The address usually arrived with the readiness polls (`podIP`); ask once for a unit adopted without one.
            await self.get(handle.iid)
            cached = self._addresses.get(handle.iid)
        if cached is None:
            execd = await self._execd_of(handle.iid)
            cached = await address.read_internal_address(execd, handle.iid)
            self._addresses[handle.iid] = cached
        return cached

    async def link(self, members: Mapping[str, InstanceHandle], topology: Topology, isolated: bool = False) -> None:
        """Replace the whole policy with "external policy + peer targets"; dataplane convergence is up to deployment."""
        if not topology.networks:
            targets: dict[str, str] = {}
        elif self._settings.link == "sandbox":
            targets = {name: handle.iid for name, handle in members.items()}
        else:
            # Already read and cached in the address stage; usually no request here.
            targets = {name: await self.internal_address(handle) for name, handle in members.items()}
        policies: list[tuple[str, dict[str, Any], str]] = []
        for name, handle in members.items():
            peers = _peers_of(name, topology, targets)
            unit = await self._unit_of(handle.iid)
            # Upstream's Docker runtime serves this route through execd's proxy, which requires the execd token.
            external = ExternalPolicy(mode="none") if isolated else unit.external
            policies.append((handle.iid, compile_policy(external, peers, self._settings), unit.token))
        # One idempotent round trip for the whole fleet instead of one per member.
        puts = [
            asyncio.ensure_future(self._api.put_policy(iid, policy, headers={EXECD_TOKEN_HEADER: token}))
            for iid, policy, token in policies
        ]
        try:
            await asyncio.gather(*puts)
        finally:
            # A failed or cancelled link takes its remaining requests down with it; none outlives the call.
            for put in puts:
                put.cancel()
            await asyncio.gather(*puts, return_exceptions=True)


def _peers_of(name: str, topology: Topology, targets: Mapping[str, str]) -> list[str]:
    """Targets of other members sharing at least one network with `name` (IPs or IDs, deduped, sorted)."""
    peers: set[str] = set()
    for net_members in topology.networks.values():
        if name in net_members:
            peers.update(targets[other] for other in net_members if other != name and other in targets)
    return sorted(peers)
