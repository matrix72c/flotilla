"""Shared unit test fixtures: a hand-written capability declaration, a matching `FakePlatform`, the shared tree, and
the spans Flotilla emits."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from flotilla.platform.base import Capabilities
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree

_FINISHED = InMemorySpanExporter()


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
        privileged=False,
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


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    """The spans finished during the test. The process's tracer provider is set once, by the first test asking."""
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(_FINISHED))
        trace.set_tracer_provider(provider)
    _FINISHED.clear()
    yield _FINISHED
    _FINISHED.clear()
