"""The privileged runtime: where OpenSandbox runs a service that is `privileged` or holds a device.

Its root holds every capability in the runtime's own user namespace, not on the host. The platform does not
narrow it, and read-only rootfs, tmpfs and `shm_size` have not been verified on it, so those requests are
combination limits this backend declares (`Capabilities.combination_errors`), not task errors.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

from flotilla.models.platform import Sandbox, SecurityOptions

#: The one capability request the privileged runtime honors, and the device it goes with.
_GRANTED = (frozenset({"NET_ADMIN"}), "tun")


def privileged_runtime(sandbox: Sandbox) -> bool:
    """Devices are only offered on the privileged runtime, because only its create path carries their extensions."""
    return sandbox.privileged or bool(sandbox.devices)


def combination_errors(sandbox: Sandbox) -> Iterator[str]:
    if not privileged_runtime(sandbox):
        return
    if sandbox.readonly_rootfs:
        yield "readonly_rootfs cannot be combined with the privileged runtime (privileged or devices)"
    if sandbox.tmpfs_mounts:
        yield "tmpfs has not been verified on the privileged runtime (privileged or devices)"
    if sandbox.shm_size_bytes is not None:
        yield "shm_size has not been verified on the privileged runtime (privileged or devices)"
    security = sandbox.security
    if security.cap_drop or security.no_new_privileges or security.seccomp_unconfined:
        yield "cap_drop, no-new-privileges and seccomp cannot narrow the privileged runtime (privileged or devices)"
    names, device = _GRANTED
    if security.cap_add and not (security.cap_add == names and device in sandbox.devices):
        yield "on the privileged runtime the only cap_add is NET_ADMIN together with /dev/net/tun"


def requested_security(sandbox: Sandbox) -> SecurityOptions:
    """What the create request carries: on the privileged runtime its root already holds NET_ADMIN in the sandbox
    network namespace, which the TUN probe verifies by creating a TAP interface, so it is not requested."""
    if privileged_runtime(sandbox):
        return replace(sandbox.security, cap_add=frozenset())
    return sandbox.security
