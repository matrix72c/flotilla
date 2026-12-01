"""`flotilla.platform.base` protocols and value types: the fake satisfies them; enum values are a public contract."""

from __future__ import annotations

from typing import get_type_hints

import httpx
import pytest

from flotilla.models.platform import cpu, memory
from flotilla.platform.base import (
    Capabilities,
    Clock,
    ErrorCategory,
    ExecOutcomeUnknown,
    Execution,
    Files,
    FlotillaError,
    InstanceStatus,
    Lifecycle,
    Network,
    Platform,
    at_stage,
)
from flotilla.platform.opensandbox import NetworkSettings, StorageSettings, build
from flotilla.testing.platform import FakePlatform, ManualClock

BOUNDARIES = (Lifecycle, Execution, Files, Network)


@pytest.mark.parametrize("boundary", [*BOUNDARIES, Platform])
def test_fake_platform_satisfies_each_boundary(platform: FakePlatform, boundary: type) -> None:
    assert isinstance(platform, boundary)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", [*BOUNDARIES, Platform])
async def test_built_backend_satisfies_each_boundary(clock: ManualClock, caps: Capabilities, boundary: type) -> None:
    platform = build(
        endpoint="http://os.test",
        credential="ak:secret",
        clock=clock,
        settings=NetworkSettings(),
        storage=StorageSettings(host_path="/mnt/shared"),
        caps=caps,
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
    )
    try:
        assert isinstance(platform, boundary)
    finally:
        await platform.aclose()


def test_platform_is_the_union_of_the_boundaries() -> None:
    def names(of: type) -> set[str]:
        # `caps` is declared by annotation only, so `dir()` does not list it.
        return {name for name in dir(of) if not name.startswith("_")} | set(get_type_hints(of))

    claimed: set[str] = set()
    for boundary in BOUNDARIES:
        assert not claimed & names(boundary)  # no call belongs to two boundaries
        claimed |= names(boundary)
    assert names(Platform) == claimed | {"caps"}


def test_manual_clock_satisfies_protocol(clock: ManualClock) -> None:
    assert isinstance(clock, Clock)


@pytest.mark.parametrize(
    ("value", "expected"), [("10", "10"), ("1000", "1000"), ("2", "2"), ("2.50", "2.5"), ("0.5", "0.5"), (2, "2")]
)
def test_cpu_is_sent_as_a_plain_decimal_string(value: object, expected: str) -> None:
    # The platform takes the string verbatim: a whole number must not arrive as `1E+1`.
    assert cpu(value) == expected


@pytest.mark.parametrize("value", ["0", "-1", "abc", "NaN", "Infinity"])
def test_cpu_refuses_anything_but_a_positive_finite_number(value: str) -> None:
    with pytest.raises(ValueError, match="CPU must be"):
        cpu(value)


@pytest.mark.parametrize(("value", "expected"), [("1000", "1000"), ("10Mi", "10Mi"), ("0.5Gi", "0.5Gi")])
def test_memory_keeps_whole_numbers_and_binary_units(value: str, expected: str) -> None:
    assert memory(value) == expected


def test_error_categories_are_stable() -> None:
    # Category values are part of the public diagnostic contract.
    assert {c.value for c in ErrorCategory} == {
        "rate_limited",
        "capacity",
        "transient",
        "image",
        "invalid",
        "not_found",
        "lost",
        "service",
    }


def test_instance_status_values() -> None:
    assert {s.value for s in InstanceStatus} == {"pending", "running", "terminal", "unknown"}


def test_at_stage_attributes_an_error_in_place() -> None:
    # A backend raises without a stage and the core sets it on the error itself, so a subclass and its attributes
    # survive; an error already attributed keeps its stage.
    unknown = ExecOutcomeUnknown("outcome unknown", stdout=b"partial", command_id="c-9")
    assert unknown.stage is None
    assert at_stage(unknown, "run") is unknown
    assert unknown.stage == "run"
    assert (unknown.stdout, unknown.command_id) == (b"partial", "c-9")
    decided = FlotillaError("decided earlier", stage="prepare", category=ErrorCategory.INVALID, retryable=False)
    assert at_stage(decided, "run").stage == "prepare"
