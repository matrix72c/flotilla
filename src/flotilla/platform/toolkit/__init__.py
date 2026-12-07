"""Shared implementation for "exec + files" backends: platforms whose instances offer a command channel and a
plain file interface (OpenSandbox, Docker, e2b).

Such a backend writes a static BusyBox into every instance, runs every command through it with exactly the
environment asked for (`wrap_argv`), and builds its `FileRoot` from BusyBox commands and the file interface
(`InstanceRoot`). Nothing above the platform layer imports this package.
"""

from flotilla.platform.toolkit.command import check_env_keys, env_aliases, redirections, wrap_argv
from flotilla.platform.toolkit.sandbox_root import (
    BUSYBOX,
    BUSYBOX_DIR,
    EXECD_OUTPUT_DIR,
    TRANSFER_LIMIT_BYTES,
    InstanceRoot,
    RootCommand,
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
    "RootCommand",
    "SandboxRoot",
    "busybox_binary",
    "check_env_keys",
    "confirm_stopped",
    "env_aliases",
    "redirections",
    "wrap_argv",
]
