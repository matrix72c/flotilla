"""What a deployment's capabilities must honor for a trial plan to open.

One list, so planning (`Refused` with origin `platform`, what `flotilla inspect` prints) and the
manager's admission at `open` report the same verdicts.
"""

from __future__ import annotations

from collections.abc import Iterator

from flotilla.core import network, volumes
from flotilla.models.plan import TrialPlan
from flotilla.platform.base import Capabilities


def admission_errors(plan: TrialPlan, caps: Capabilities) -> Iterator[str]:
    """Every way this deployment's capabilities fall short of the plan, per unit first, then the plan as a whole."""
    for name, unit in sorted(plan.units.items()):
        if unit.non_root_image_user is not None and not caps.non_root_image_user:
            yield f"{name}: deployment requires a root image, but image USER is {unit.non_root_image_user!r}"
        if unit.hostname and not caps.hostname:
            yield f"{name}: deployment cannot set hostname {unit.hostname!r} for gethostname()"
        if unit.tty and not caps.tty:
            yield f"{name}: deployment cannot allocate a tty"
        if unit.stdin_open and not caps.stdin_open:
            yield f"{name}: deployment cannot keep stdin open (stdin_open)"
        if unit.memswap_limit is not None and not caps.memswap_limit:
            yield f"{name}: deployment cannot set memswap_limit"
        requested = unit.requirements
        if requested.storage_mb is not None and not caps.storage_limit:
            yield f"{name}: deployment cannot set storage_mb"
        if requested.gpus and not caps.gpus:
            yield f"{name}: deployment cannot request gpus"
        if requested.gpu_types and not caps.gpu_types:
            yield f"{name}: deployment cannot select gpu_types"
        if requested.tpu is not None and not caps.tpu:
            yield f"{name}: deployment cannot request a tpu"
        if requested.os != "linux" and requested.os not in caps.supported_os:
            yield f"{name}: deployment cannot select os {requested.os!r}"
        try:
            caps.require_filesystem(
                unit.readonly_rootfs,
                unit.tmpfs_mounts,
                memory=unit.resources.memory,
                volume_paths=tuple(m.mount_path for m in unit.mounts)
                + tuple(m.mount_path for m in plan.external_mounts.get(name, ())),
                shm_size_bytes=unit.shm_size_bytes,
                framework_tmpfs=volumes.framework_tmpfs(unit, caps.max_transfer_bytes),
            )
        except ValueError as exc:
            yield f"{name}: {exc}"
        if options := sorted(unit.security.options - caps.security):
            yield f"{name}: deployment cannot apply security options {options}"
        elif unit.uploads and (unit.context.uid, unit.context.gid) != (0, 0):
            dropped = sorted(cap for cap in caps.file_owner_needs if not unit.security.keeps(cap))
            if dropped:
                yield (
                    f"{name}: uploads owned by {unit.context.uid}:{unit.context.gid} require "
                    f"capabilities removed by cap_drop: {', '.join(dropped)}"
                )
        if unit.mounts and not caps.shared_volume:
            yield f"{name}: file-backed mounts require attempt-owned storage"
        if unit.udp_ports and not caps.link_udp:
            yield f"{name}: UDP ports declared, but this deployment lacks link_udp"
        if missing := sorted(unit.devices - caps.devices):
            yield f"{name}: deployment does not support devices {missing}"
        if unit.privileged and not caps.privileged:
            yield f"{name}: deployment cannot run a privileged service"
        if unit.sysctls and not caps.sysctls:
            yield f"{name}: deployment cannot set sysctls {sorted(unit.sysctls)}"
        if (unit.dns or unit.dns_search or unit.dns_opt) and not caps.dns:
            yield f"{name}: deployment cannot configure the service's resolver (dns, dns_search, dns_opt)"
        for message in caps.combination_errors(unit):
            yield f"{name}: {message}"
    if plan.external.mode not in caps.external_forms:
        yield f"deployment cannot let services reach the network as {plan.external.mode!r} ([environment] network_mode)"
    topology = network.topology(plan)
    if topology.linked() and (not caps.link or len(topology.members()) > caps.link_max_members):
        yield "deployment cannot connect this task's services"
    if any(plan.external_mounts.values()) and not caps.shared_volume:
        yield "deployment does not support external shared volumes"
    if any(net.addresses for net in plan.networks.values()) and not caps.static_ip:
        yield "deployment cannot give a service a fixed address (ipv4_address, ipv6_address)"
    if any(net.ipam is not None for net in plan.networks.values()) and not caps.ipam:
        yield "deployment cannot apply a network's own ipam configuration"
    if any(v.driver is not None for v in plan.volumes) and not caps.volume_driver:
        yield "deployment cannot apply a named volume's driver or driver_opts"
    if plan.volumes and not caps.shared_volume:
        yield "deployment does not support shared trial volumes"
