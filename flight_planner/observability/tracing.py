"""Custom OpenTelemetry span instrumentation with PII-safe attributes and Cloud Trace export."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Span, Status, StatusCode

from .redaction import redact_data, redact_text

logger = logging.getLogger(__name__)

TRACER_NAME: str = "flight_planner"
TRACER_VERSION: str = "1.0.0"

_configured_provider: TracerProvider | None = None


def _sanitize_span_attributes(attributes: dict[str, Any] | None) -> dict[str, Any]:
    """Convert and PII-redact arbitrary attributes into valid OTel primitive types."""
    if not attributes:
        return {}
    redacted = redact_data(attributes)
    clean: dict[str, Any] = {}
    for key, val in redacted.items():
        if val is None:
            continue
        if isinstance(val, (bool, int, float, str)):
            clean[str(key)] = val
        elif isinstance(val, (list, tuple)):
            clean[str(key)] = [
                item if isinstance(item, (bool, int, float, str)) else str(item)
                for item in val
            ]
        else:
            clean[str(key)] = str(val)
    return clean


def set_safe_span_attributes(span: Span, attributes: dict[str, Any]) -> None:
    """Attach PII-redacted attributes to an active OpenTelemetry span."""
    for key, val in _sanitize_span_attributes(attributes).items():
        span.set_attribute(key, val)


def configure_tracing(
    *,
    service_name: str = "flightplanner-adk",
    enable_cloud_trace: bool | None = None,
    exporter: SpanExporter | None = None,
    force: bool = False,
) -> TracerProvider:
    """Configure an OpenTelemetry `TracerProvider` for custom spans.

    - In unit tests, pass an `InMemorySpanExporter()` with `force=True` (or attach a
      `SimpleSpanProcessor` to the returned provider).
    - In GCP Cloud Run, when `ADK_TRACE_TO_CLOUD=true` (or `enable_cloud_trace=True`)
      and `opentelemetry-exporter-gcp-trace` is installed, automatically attaches
      `CloudTraceSpanExporter`.
    """
    global _configured_provider

    current = trace.get_tracer_provider()
    if isinstance(current, TracerProvider) and not force:
        if exporter is not None:
            current.add_span_processor(SimpleSpanProcessor(exporter))
        return current

    resource = Resource.create(
        {
            "service.name": service_name,
            "service.version": TRACER_VERSION,
        }
    )
    provider = TracerProvider(resource=resource)

    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))

    should_export_gcp = (
        enable_cloud_trace
        if enable_cloud_trace is not None
        else os.getenv("ADK_TRACE_TO_CLOUD", "false").strip().lower() == "true"
    )
    if should_export_gcp:
        try:
            from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter  # type: ignore[import-not-found]

            provider.add_span_processor(BatchSpanProcessor(CloudTraceSpanExporter()))
        except Exception as exc:  # pragma: no cover - optional GCP runtime exporter
            logger.debug("CloudTraceSpanExporter unavailable; skipping GCP export: %s", exc)

    # OpenTelemetry prevents silently replacing a real provider via set_tracer_provider;
    # store reference so callers/tests can always use the configured provider cleanly.
    if not isinstance(current, TracerProvider):
        trace.set_tracer_provider(provider)
    _configured_provider = provider
    return provider


def get_tracer(name: str = TRACER_NAME) -> trace.Tracer:
    """Return the OpenTelemetry tracer for custom Flight Planner spans."""
    if _configured_provider is not None:
        return _configured_provider.get_tracer(name, TRACER_VERSION)
    return trace.get_tracer(name, TRACER_VERSION)


def reset_tracer_provider() -> None:
    """Reset the module-level custom provider override (for test isolation)."""
    global _configured_provider
    _configured_provider = None


@contextmanager
def start_custom_span(
    name: str,
    *,
    attributes: dict[str, Any] | None = None,
    parent_span: Span | None = None,
) -> Iterator[Span]:
    """Context manager creating a PII-safe custom OpenTelemetry span with timing & error status."""
    tracer = get_tracer()
    ctx = trace.set_span_in_context(parent_span) if parent_span is not None else None
    safe_attrs = _sanitize_span_attributes(attributes)
    started = time.perf_counter()

    # Disable OTel's automatic exception status/recording so raw PII in exception
    # messages never overwrites our redacted status or leaks into Cloud Trace.
    with tracer.start_as_current_span(
        name,
        context=ctx,
        attributes=safe_attrs,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield span
            span.set_status(Status(StatusCode.OK))
        except Exception as exc:
            redacted_err = redact_text(str(exc)).text
            span.add_event(
                "exception",
                {
                    "exception.type": type(exc).__name__,
                    "exception.message": redacted_err,
                },
            )
            span.set_status(Status(StatusCode.ERROR, f"{type(exc).__name__}: {redacted_err}"))
            raise
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
            span.set_attribute("flight_planner.duration_ms", duration_ms)
