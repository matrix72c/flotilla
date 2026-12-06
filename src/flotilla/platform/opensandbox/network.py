"""The OpenSandbox network part: peers and egress compiled into one policy per instance, names into `/etc/hosts`."""

from __future__ import annotations

import asyncio
import ipaddress
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from flotilla.platform.base import ErrorCategory, ExternalPolicy, FlotillaError, InstanceHandle, Topology
from flotilla.platform.opensandbox import address, hosts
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
    """Both halves land in one `networkPolicy` per instance: its egress, plus its peers as allowed targets."""

    async def connect(self, members: Mapping[str, InstanceHandle], topology: Topology) -> None:
        """Peers are allowed in each member's policy, then names go into each `/etc/hosts`.

        A lone instance looks nothing up: its hosts are written only for `extra_hosts`, so a deployment with no
        internal address per sandbox still runs it.
        """
        addresses = await self._addresses_of(members) if len(members) > 1 else {}
        if topology.linked():
            if self._settings.link == "sandbox":
                targets = {name: handle.iid for name, handle in members.items()}
            else:
                targets = addresses
            linked = {name: members[name] for name in sorted(topology.members())}
            for name, handle in linked.items():
                self._peers[handle.iid] = tuple(_peers_of(name, topology, targets))
            await self._put_policies(list(linked.values()))
        writes = [
            self._write_hosts(name, handle, hosts.entries(topology, name, addresses))
            for name, handle in sorted(members.items())
            if len(members) > 1 or name in topology.extra_hosts
        ]
        await asyncio.gather(*writes)

    async def set_egress(self, handle: InstanceHandle, policy: ExternalPolicy) -> None:
        unit = await self._unit_of(handle.iid)
        # Compiled first, so a policy this deployment cannot express is refused before it is recorded.
        compile_policy(policy, self._peers.get(handle.iid, ()), self._settings)
        self._units[handle.iid] = replace(unit, external=policy)
        await self._put_policies([handle])

    async def _addresses_of(self, members: Mapping[str, InstanceHandle]) -> dict[str, str]:
        names = sorted(members)
        found = await asyncio.gather(*(self._address(members[name]) for name in names))
        return dict(zip(names, found, strict=True))

    async def _address(self, handle: InstanceHandle) -> str:
        cached = self._addresses.get(handle.iid)
        if cached is None:
            # The address usually arrived with the readiness polls (`podIP`); ask once for a unit adopted without one.
            await self.get(handle.iid)
            cached = self._addresses.get(handle.iid)
        if cached is None:
            await self._tool(handle.iid)
            execd = await self._execd_of(handle.iid)
            cached = await address.read_internal_address(execd, handle.iid)
            self._addresses[handle.iid] = cached
        return cached

    async def _put_policies(self, handles: Sequence[InstanceHandle]) -> None:
        """Replace each instance's whole policy with "egress + peer targets"; dataplane convergence is up to the
        deployment."""
        policies: list[tuple[str, dict[str, Any], str]] = []
        for handle in handles:
            unit = await self._unit_of(handle.iid)
            policy = compile_policy(unit.external, self._peers.get(handle.iid, ()), self._settings)
            policies.append((handle.iid, policy, unit.token))
        # One round trip for the whole group instead of one per member. Upstream's Docker runtime serves this
        # route through execd's proxy, which requires the execd token.
        puts = [
            asyncio.ensure_future(self._api.put_policy(iid, policy, headers={EXECD_TOKEN_HEADER: token}))
            for iid, policy, token in policies
        ]
        try:
            await asyncio.gather(*puts)
        finally:
            # A failed or cancelled call takes its remaining requests down with it; none outlives the call.
            for put in puts:
                put.cancel()
            await asyncio.gather(*puts, return_exceptions=True)

    async def _write_hosts(self, name: str, handle: InstanceHandle, lines: list[tuple[str, tuple[str, ...]]]) -> None:
        """Read the original hosts, replace the marked block, write, and verify by reading back."""
        await self._tool(handle.iid)  # hosts is read with BusyBox's base64, before any main process has started
        execd = await self._execd_of(handle.iid)
        original = (await execd.read_file(hosts.PATH)).decode()
        content = hosts.merge(original, hosts.block(lines)).encode()
        await execd.write_file(hosts.PATH, content, mode=0o644, uid=0, gid=0)
        if await execd.read_file(hosts.PATH) != content:
            raise FlotillaError(
                f"{name}: /etc/hosts read-back differs from what was written (the platform may rewrite it at runtime)",
                category=ErrorCategory.INVALID,
                retryable=False,
                service=name,
            )


def _peers_of(name: str, topology: Topology, targets: Mapping[str, str]) -> list[str]:
    """Targets of other members sharing at least one network with `name` (IPs or IDs, deduped, sorted)."""
    peers: set[str] = set()
    for net in topology.networks.values():
        if name in net.members:
            peers.update(targets[other] for other in net.members if other != name and other in targets)
    return sorted(peers)
