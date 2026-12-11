"""OpenTelemetry spans of a run's phases, through the API's global tracer.

Flotilla depends on the OpenTelemetry API alone: the host process installs a tracer provider and decides where the
spans go; with none installed every span here is a no-op. A span nests under the span current where its phase
starts, so a caller that makes its own span current around `Flotilla.run` gets the run's phases beneath it. Like the
runtime events, spans carry ids, durations and outcomes, never argv, output, environment values or credentials.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import Span, Status, StatusCode
from opentelemetry.util.types import AttributeValue

from flotilla.models.platform import FlotillaError

_tracer = trace.get_tracer("flotilla")


def category(exc: BaseException) -> str:
    """A failure's category: a `FlotillaError`'s own, else the exception's class name."""
    return exc.category.value if isinstance(exc, FlotillaError) else type(exc).__name__


@contextmanager
def span(
    name: str, attributes: Mapping[str, AttributeValue | None] | None = None, *, parent: Context | None = None
) -> Iterator[Span]:
    """A span current for the block, under `parent` when given; `None` attributes are left out.

    An exception out of the block marks the span failed with its category as `error.type`; the message is not
    recorded. Cancellation is not a failure.
    """
    values = {key: value for key, value in (attributes or {}).items() if value is not None}
    with _tracer.start_as_current_span(
        name, context=parent, attributes=values, record_exception=False, set_status_on_exception=False
    ) as current:
        try:
            yield current
        except Exception as exc:
            kind = category(exc)
            current.set_attribute("error.type", kind)
            current.set_status(Status(StatusCode.ERROR, kind))
            raise
