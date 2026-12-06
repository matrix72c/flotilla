"""Shared unit test fixtures: a hand-written capability declaration, a matching `FakePlatform`, and the shared tree."""

from __future__ import annotations

import pytest

from flotilla.platform.base import Capabilities
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree


@pytest.fixture
def caps() -> Capabilities:
    """Test capability declaration: link available, address via exec, list visibility within 30s."""
    return Capabilities(
        max_label_value_len=63,
        list_visibility_s=30.0,
        max_ttl_seconds=21600,
        link=True,
        link_udp=False,
        link_max_members=10,
        external_forms=frozenset({"none", "any"}),
        shared_volume=True,
        privileged_runtime=False,
        devices=frozenset(),
    )


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def platform(caps: Capabilities, clock: ManualClock) -> FakePlatform:
    return FakePlatform(caps, clock=clock)


@pytest.fixture
def tree(platform: FakePlatform) -> SharedTree:
    return SharedTree(platform)
