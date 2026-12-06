"""Resolving a Compose or Actor `user` to `uid:gid` from an image's own account files, as Docker does."""

from __future__ import annotations


def resolve_user(user: str, passwd: str | None, group: str | None) -> tuple[int, int]:
    """`user` is `<user>` or `<user>:<group>`, each a name or a number.

    A name must be in `passwd` (`group` for the group); a number need not be. Without a group the primary group is
    the user's line in `passwd`, or 0 for a number that has none. A file that is absent (None) holds no names.
    Raises `ValueError` for a name that cannot be found.
    """
    name, colon, group_name = user.partition(":")
    if not name or (colon and not group_name):
        raise ValueError(f"invalid user {user!r}")
    users = _entries(passwd, 4)
    if name.isdecimal():
        uid = int(name)
        line = next((fields for fields in users if fields[2] == name), None)
    else:
        line = next((fields for fields in users if fields[0] == name), None)
        if line is None:
            raise ValueError(f"no user {name!r} in /etc/passwd")
        uid = _number(line[2], f"uid of {name!r}")
    if not colon:
        return uid, 0 if line is None else _number(line[3], f"gid of {name!r}")
    if group_name.isdecimal():
        return uid, int(group_name)
    entry = next((fields for fields in _entries(group, 3) if fields[0] == group_name), None)
    if entry is None:
        raise ValueError(f"no group {group_name!r} in /etc/group")
    return uid, _number(entry[2], f"gid of group {group_name!r}")


def _entries(text: str | None, width: int) -> list[list[str]]:
    rows = (line.split(":") for line in (text or "").splitlines() if line and not line.startswith("#"))
    return [row for row in rows if len(row) >= width]


def _number(value: str, what: str) -> int:
    if not value.isdecimal():
        raise ValueError(f"{what} is not a number: {value!r}")
    return int(value)
