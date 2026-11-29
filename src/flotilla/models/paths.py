"""Path rules for task inputs: canonical relative paths.

A key that escapes its root is a task input error, and it has to be caught before anything
is created, not after a sandbox is already running with the wrong mount.
"""

from __future__ import annotations


def relative_path(value: str) -> str:
    if not isinstance(value, str) or not value or any(p in ("", ".", "..") for p in value.split("/")):
        raise ValueError(f"expected canonical relative path: {value!r}")
    if "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("paths cannot contain backslashes or control characters")
    return value


#: Names reserved at the top of the storage roots on shared storage: the runtime's own
#: directories, so no platform root may claim them.
RESERVED = frozenset({"launches", "share"})
