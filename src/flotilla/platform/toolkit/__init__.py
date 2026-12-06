"""Shared implementation for "exec + files" backends: platforms whose instances offer only a command channel and
a plain file interface (OpenSandbox, e2b).

Such a backend writes a static BusyBox into every instance and builds its `FileRoot` from BusyBox commands and the
file interface (`SandboxRoot`). Nothing above the platform layer imports this package; a backend with native file
semantics (Docker) does not use it.
"""

from flotilla.platform.toolkit.sandbox_root import (
    BUSYBOX,
    BUSYBOX_DIR,
    EXECD_OUTPUT_DIR,
    TRANSFER_LIMIT_BYTES,
    InstanceRoot,
    SandboxRoot,
    busybox_binary,
)
from flotilla.platform.toolkit.stopping import confirm_stopped

__all__ = [
    "BUSYBOX",
    "BUSYBOX_DIR",
    "EXECD_OUTPUT_DIR",
    "TRANSFER_LIMIT_BYTES",
    "InstanceRoot",
    "SandboxRoot",
    "busybox_binary",
    "confirm_stopped",
]
