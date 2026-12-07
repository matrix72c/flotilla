"""Docker networks for one environment: a network per Compose network, and one egress network.

Each Compose network of an environment is a Docker network of its own, `internal` (no route out) with no address
on the host side (`inhibit_ipv4`), so its members reach each other and nothing else. Docker's embedded DNS
resolves each member's names (service name, aliases, hostname, `container_name`) on the networks they are
declared for, and only for members sharing that network. `extra_hosts` go into `/etc/hosts`.

Egress `any` is membership of the environment's egress network: an ordinary bridge with inter-container traffic
disabled (`enable_icc = false`), so it leads out without letting the environment's members reach each other over
it; another environment has its own. Egress `none` is not being on it. `set_egress` joins or leaves it while the
instance runs. An allowlist has no Docker form, so the backend does not offer it.

A network goes when the last instance on it is deleted. Networks a client never got to delete (it crashed, or its
containers expired) are pruned by the next environment that connects, once unused for `STALE`.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field

from flotilla.platform.base import (
    ErrorCategory,
    ExternalPolicy,
    FlotillaError,
    InstanceHandle,
    Topology,
)
from flotilla.platform.docker.api import DockerApi, Entry, pack
from flotilla.platform.docker.commands import RUN_DIR, Commands
from flotilla.platform.toolkit import BUSYBOX

#: Label on every network this backend creates: `link:<Compose network>` or `egress`.
NETWORK_LABEL = "flotilla.docker/network"
EGRESS = "egress"
#: An unused network of this backend older than this belongs to no live environment.
STALE = "10m"
HOSTS = "/etc/hosts"
BEGIN = "# BEGIN flotilla"
END = "# END flotilla"


@dataclass
class _Environment:
    egress: str  # name of its egress network
    labels: Mapping[str, str]  # labels its members share, put on its networks
    members: set[str] = field(default_factory=set)
    networks: set[str] = field(default_factory=set)  # every network created for it
    joined: set[str] = field(default_factory=set)  # members on the egress network


def hosts_block(extra: Mapping[str, str]) -> str:
    by_address: dict[str, set[str]] = {}
    for host, address in extra.items():
        by_address.setdefault(address, set()).add(host)
    body = "".join(f"{address}\t{' '.join(sorted(hosts))}\n" for address, hosts in sorted(by_address.items()))
    return f"{BEGIN}\n{body}{END}\n"


def merge_hosts(original: str, block: str) -> str:
    """`original` with its flotilla block replaced by `block`, or `block` appended; other lines kept."""
    lines = original.splitlines(keepends=True)
    try:
        start = next(i for i, line in enumerate(lines) if line.rstrip("\n") == BEGIN)
        end = next(i for i in range(start, len(lines)) if lines[i].rstrip("\n") == END)
    except StopIteration:
        prefix = original if not original or original.endswith("\n") else original + "\n"
        return prefix + block
    return "".join(lines[:start]) + block + "".join(lines[end + 1 :])


class Networks:
    def __init__(self, api: DockerApi, commands: Commands) -> None:
        self._api = api
        self._commands = commands
        self._policy: dict[str, ExternalPolicy] = {}  # iid -> egress asked for (create, then `set_egress`)
        self._environment: dict[str, _Environment] = {}  # iid -> its environment, once connected

    def remember(self, iid: str, policy: ExternalPolicy) -> None:
        self._policy[iid] = policy

    async def connect(
        self, members: Mapping[str, InstanceHandle], topology: Topology, labels: Mapping[str, Mapping[str, str]]
    ) -> None:
        """`labels` are each member's container labels; the ones they all share go on the networks."""
        await self._prune()
        shared = _shared(list(labels.values()))
        token = secrets.token_hex(6)
        env = _Environment(egress=f"flotilla-{token}-egress", labels=shared)
        for handle in members.values():
            env.members.add(handle.iid)
            self._environment[handle.iid] = env
        for index, (name, net) in enumerate(sorted(topology.networks.items())):
            if not net.members:
                continue
            network = f"flotilla-{token}-{index}"
            await self._create(network, {**shared, NETWORK_LABEL: f"link:{name}"}, egress=False)
            env.networks.add(network)
            for member in sorted(net.members):
                aliases = sorted(host for host, named in net.names.items() if member in named)
                await self._join(network, members[member].iid, aliases)
        for handle in members.values():
            if self._policy.get(handle.iid, ExternalPolicy(mode="none")).mode == "any":
                await self._join_egress(env, handle.iid)
        for member, extra in sorted(topology.extra_hosts.items()):
            if extra:
                await self._write_hosts(members[member].iid, extra)

    async def set_egress(self, iid: str, policy: ExternalPolicy) -> None:
        if policy.mode == "allowlist":
            raise FlotillaError(
                "docker cannot restrict egress to an allowlist", category=ErrorCategory.INVALID, retryable=False
            )
        self._policy[iid] = policy
        env = self._environment.get(iid)
        if env is None:
            return  # applied when its environment connects
        if policy.mode == "any":
            await self._join_egress(env, iid)
        elif iid in env.joined:
            await self._api.request(
                "POST",
                f"/networks/{env.egress}/disconnect",
                "leave the egress network",
                json_body={"Container": iid, "Force": True},
                ok=(200, 404),
            )
            env.joined.discard(iid)

    def forget(self, iid: str) -> set[str]:
        """Drop the instance; the networks of its environment once it was the last member there."""
        self._policy.pop(iid, None)
        env = self._environment.pop(iid, None)
        if env is None:
            return set()
        env.members.discard(iid)
        env.joined.discard(iid)
        return set() if env.members else env.networks | {env.egress}

    async def release(self, names: set[str]) -> None:
        """Delete each of this backend's networks among `names` that no container is on any more."""
        for name in sorted(names):
            try:
                info = await self._api.json("GET", f"/networks/{name}", "inspect network")
            except FlotillaError as exc:
                if exc.category is ErrorCategory.NOT_FOUND:
                    continue
                raise
            if NETWORK_LABEL not in (info.get("Labels") or {}) or info.get("Containers"):
                continue
            await self._api.request("DELETE", f"/networks/{name}", "delete network", ok=(200, 204, 404, 409))

    async def _prune(self) -> None:
        filters = json.dumps({"label": [NETWORK_LABEL], "until": [STALE]})
        await self._api.request("POST", "/networks/prune", "prune networks", params={"filters": filters})

    async def _create(self, name: str, labels: Mapping[str, str], *, egress: bool) -> None:
        options = (
            {"com.docker.network.bridge.enable_icc": "false"}
            if egress
            else {"com.docker.network.bridge.inhibit_ipv4": "true"}
        )
        await self._api.request(
            "POST",
            "/networks/create",
            f"create network {name}",
            json_body={
                "Name": name,
                "Driver": "bridge",
                "Internal": not egress,
                "Labels": dict(labels),
                "Options": options,
            },
            ok=(201,),
        )

    async def _join(self, network: str, iid: str, aliases: list[str]) -> None:
        await self._api.request(
            "POST",
            f"/networks/{network}/connect",
            f"connect to network {network}",
            json_body={"Container": iid, "EndpointConfig": {"Aliases": aliases}},
            ok=(200,),
        )

    async def _join_egress(self, env: _Environment, iid: str) -> None:
        """Join the environment's egress network, making it first when it does not exist (yet, or any more: an
        egress network nobody is on is pruned like any unused one)."""
        if iid in env.joined:
            return
        try:
            await self._join(env.egress, iid, [])
        except FlotillaError as exc:
            if exc.category is not ErrorCategory.NOT_FOUND:
                raise
            await self._create(env.egress, {**env.labels, NETWORK_LABEL: EGRESS}, egress=True)
            env.networks.add(env.egress)
            await self._join(env.egress, iid, [])
        env.joined.add(iid)

    async def _write_hosts(self, iid: str, extra: Mapping[str, str]) -> None:
        """Docker bind-mounts `/etc/hosts` and edits its own lines in place, so the block is written into the
        mounted file from a staged one (an archive would only replace the file underneath the mount, and `cp`
        refuses a mount point)."""
        original = await self._read(iid, HOSTS)
        content = merge_hosts(original.decode(), hosts_block(extra)).encode()
        staged = f"hosts-{secrets.token_hex(6)}"
        await self._api.put_archive(iid, RUN_DIR, pack([Entry(staged, 0o644, 0, 0, content)]))
        copied = await self._commands.plain(
            iid, (BUSYBOX, "sh", "-c", f'cat "$1" >{HOSTS}', "sh", f"{RUN_DIR}/{staged}")
        )
        await self._commands.plain(iid, (BUSYBOX, "rm", "-f", f"{RUN_DIR}/{staged}"))
        if copied.exit_code != 0 or await self._read(iid, HOSTS) != content:
            raise FlotillaError(
                f"{HOSTS} of {iid[:12]} could not be written", category=ErrorCategory.TRANSIENT, retryable=True
            )

    async def _read(self, iid: str, path: str) -> bytes:
        result = await self._commands.plain(iid, (BUSYBOX, "cat", path))
        if result.exit_code != 0:
            raise FlotillaError(
                f"{path} of {iid[:12]} cannot be read", category=ErrorCategory.TRANSIENT, retryable=True
            )
        return result.stdout


def _shared(labels: list[Mapping[str, str]]) -> dict[str, str]:
    if not labels:
        return {}
    first, *rest = labels
    return {key: value for key, value in first.items() if all(other.get(key) == value for other in rest)}
