"""Running an exact argv with an exact environment through the instance's BusyBox: what a backend whose command
channel merges its own environment (OpenSandbox execd, Docker exec) wraps every command in."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping, Sequence

from flotilla.platform.base import ErrorCategory, FlotillaError, ProcessSpec
from flotilla.platform.toolkit.sandbox_root import BUSYBOX

_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")  # variable names referenceable as "$K" in sh
#: Other names (Docker allows `discovery.type`) travel in the request's environment under this prefix plus an
#: index; the wrapper restores the original name for `env -i`, which clears the alias.
_ENV_ALIAS = "FLOTILLA_ENV_"


def check_env_keys(env: Mapping[str, str]) -> None:
    """Accept the names Docker accepts: non-empty, without `=` or NUL. A leading `-` would be read as an `env`
    option, and the alias prefix is reserved."""
    bad = sorted(key for key in env if not key or "=" in key or "\0" in key or key.startswith(("-", _ENV_ALIAS)))
    if bad:
        raise FlotillaError(
            f"invalid environment variable names (empty, containing '=' or NUL, or starting with '-' or {_ENV_ALIAS}): "
            f"{bad!r}",
            category=ErrorCategory.INVALID,
            retryable=False,
        )


def env_aliases(env_keys: Sequence[str]) -> dict[str, str]:
    """Request `envs` name for each key: itself if sh can reference it, else `FLOTILLA_ENV_<n>` (sorted order)."""
    others = sorted(key for key in env_keys if not _ENV_KEY.fullmatch(key))
    return {key: key for key in env_keys if _ENV_KEY.fullmatch(key)} | {
        key: f"{_ENV_ALIAS}{n}" for n, key in enumerate(others)
    }


def wrap_argv(argv: Sequence[str], env_keys: Sequence[str], redirects: str = "") -> list[str]:
    """Wrap with `env -i` to clear the inherited env, bring back only `env_keys` by name, then exec the argv.

    Values reach sh's env via the request `envs`; sh expands `K="$K"` for `env -i`; `$0` is `flotilla`, `"$@"` the
    original argv. A name sh cannot reference is quoted and reads its value from its alias (`env_aliases`). The
    script holds only names, never values. Keys are sorted (deterministic). `redirects` (`redirections`) is
    applied by the outermost shell, so the streams it opens pass through every `exec` to the argv.
    """
    aliases = sorted(env_aliases(env_keys).items())
    assigns = "".join(f'{shlex.quote(key)}="${alias}" ' for key, alias in aliases)
    command = f'exec {BUSYBOX} env -i {assigns}"$@"{redirects}'
    if "HOME" not in env_keys:
        # Resolve inside the cleared environment, after execd applies uid/gid.
        # Never reuse the daemon's HOME or load a login shell. Read passwd on
        # each execution so user changes within a running sandbox take effect.
        # The intermediate shell still reads values by alias; only the final `env -i` restores the names.
        carried = "".join(f'{alias}="${alias}" ' for _, alias in aliases)
        defaults = (
            'HOME="$("$0" awk -F: -v uid="$("$0" id -u)" '
            "'$3 == uid {print $6; exit}' /etc/passwd 2>/dev/null)\"; "
            f'exec "$0" env -i HOME="${{HOME:-/}}" {assigns}"$@"'
        )
        command = f'exec {BUSYBOX} env -i {carried}{BUSYBOX} sh -c {shlex.quote(defaults)} {BUSYBOX} "$@"{redirects}'
    return [BUSYBOX, "sh", "-c", command, "flotilla", *argv]


def redirections(proc: ProcessSpec) -> str:
    """The shell redirections of `proc`'s standard streams, each path quoted, with a leading space."""
    pairs = (("<", proc.stdin), (">", proc.stdout), ("2>", proc.stderr))
    return "".join(f" {op}{shlex.quote(path)}" for op, path in pairs if path is not None)
