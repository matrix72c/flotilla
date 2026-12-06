"""A `user` resolved against an image's own account files, by Docker's rules."""

from __future__ import annotations

import pytest

from flotilla.models.identity import resolve_user

PASSWD = "root:x:0:0:root:/root:/bin/sh\n# a comment\npicker:x:1001:202::/home/picker:/bin/sh\n"
GROUP = "root:x:0:\nstaff:x:50:\nnight:x:7:picker\n"


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        ("picker", (1001, 202)),
        ("1001", (1001, 202)),
        ("4242", (4242, 0)),
        ("picker:staff", (1001, 50)),
        ("picker:9", (1001, 9)),
        ("4242:night", (4242, 7)),
        ("0:0", (0, 0)),
    ],
)
def test_names_and_numbers_resolve_as_docker_does(user: str, expected: tuple[int, int]) -> None:
    assert resolve_user(user, PASSWD, GROUP) == expected


@pytest.mark.parametrize(
    ("user", "passwd", "group", "message"),
    [
        ("clerk", PASSWD, GROUP, "no user 'clerk'"),
        ("picker:day", PASSWD, GROUP, "no group 'day'"),
        ("picker", None, GROUP, "no user 'picker'"),
        ("1001:staff", PASSWD, None, "no group 'staff'"),
        ("picker:", PASSWD, GROUP, "invalid user"),
        ("", PASSWD, GROUP, "invalid user"),
    ],
)
def test_a_name_that_is_not_there_is_refused(user: str, passwd: str | None, group: str | None, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        resolve_user(user, passwd, group)


def test_numbers_need_no_account_files() -> None:
    assert resolve_user("1001", None, None) == (1001, 0)
    assert resolve_user("1001:5", None, None) == (1001, 5)
