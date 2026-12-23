"""Cloud-Logging-compatible structured JSON logging with OTel trace correlation and PII scrubbing.

Key capabilities:
1. Emits one single-line JSON object per log record (parses natively in Google Cloud
   Logging with `severity`, `timestamp`, `message`, `event`, and structured `fields`).
2. Automatically correlates logs with the active OpenTelemetry span (`trace_id`, `span_id`,
   `logging.googleapis.com/trace`, `logging.googleapis.com/spanId`) so Cloud Logging and
   Cloud Trace link together seamlessly in the GCP Console.
3. Passes every message, structured field, and exception traceback through `redact_text` /
   `redact_data` before serialization so PII and secrets never reach stdout/stderr logs.
4. Writes to `sys.stderr` by default so stdio MCP servers never corrupt JSON-RPC on `stdout`.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Any, TextIO

from opentelemetry import trace

from .redaction import redact_data, redact_text

_SEVERITY_MAP: dict[int, str] = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "WARNING",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "CRITICAL",
}


class StructuredJsonFormatter(logging.Formatter):
    """Logging formatter emitting PII-redacted, trace-correlated Cloud Logging JSON."""

    def __init__(self, *, service_name: str = "flightplanner-adk") -> None:
        super().__init__()
        self._service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S.%f"
        )[:-3] + "Z"

        raw_message = record.getMessage()
        redacted_msg = redact_text(raw_message)

        payload: dict[str, Any] = {
            "timestamp": ts,
            "severity": _SEVERITY_MAP.get(record.levelno, record.levelname),
            "service": self._service_name,
            "logger": record.name,
            "event": getattr(record, "event_type", "log.message"),
            "message": redacted_msg.text,
        }

        if redacted_msg.redacted:
            payload["pii_redacted_in_message"] = redacted_msg.categories

        extra_fields = getattr(record, "structured_fields", None)
        if isinstance(extra_fields, dict) and extra_fields:
            payload["fields"] = redact_data(extra_fields)

        # Resolve active span from explicit record attribute or current OTel context
        span = getattr(record, "otel_span", None) or trace.get_current_span()
        if span is not None:
            ctx = span.get_span_context()
            if ctx is not None and ctx.is_valid:
                trace_id = format(ctx.trace_id, "032x")
                span_id = format(ctx.span_id, "016x")
                sampled = bool(ctx.trace_flags.sampled)
                payload["trace_id"] = trace_id
                payload["span_id"] = span_id
                payload["trace_sampled"] = sampled
                project_id = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
                if project_id:
                    payload["logging.googleapis.com/trace"] = (
                        f"projects/{project_id}/traces/{trace_id}"
                    )
                payload["logging.googleapis.com/spanId"] = span_id
                payload["logging.googleapis.com/trace_sampled"] = sampled

        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info)).text

        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_structured_logging(
    *,
    level: str | int | None = None,
    stream: TextIO | None = None,
    logger_name: str = "flight_planner",
    force: bool = False,
) -> logging.Logger:
    """Configure the `flight_planner` logger hierarchy for structured JSON output.

    Writes to `sys.stderr` by default so stdio MCP transports stay uncorrupted.
    """
    target_logger = logging.getLogger(logger_name)
    resolved_level_str = (
        level
        if isinstance(level, int)
        else (level or os.getenv("LOG_LEVEL") or os.getenv("ADK_LOG_LEVEL") or "INFO").upper()
    )
    target_logger.setLevel(resolved_level_str)

    has_json_handler = any(
        isinstance(h.formatter, StructuredJsonFormatter) for h in target_logger.handlers
    )
    if force:
        target_logger.handlers.clear()
        has_json_handler = False

    if not has_json_handler:
        handler = logging.StreamHandler(stream or sys.stderr)
        handler.setFormatter(StructuredJsonFormatter())
        target_logger.addHandler(handler)

    # Prevent duplicate plain-text formatting from root logger handlers
    target_logger.propagate = False
    return target_logger


def log_event(
    logger: logging.Logger,
    level: int,
    event_type: str,
    message: str,
    *,
    span: trace.Span | None = None,
    exc_info: Any = None,
    **fields: Any,
) -> None:
    """Emit a structured JSON log event with automatic PII redaction and trace correlation."""
    logger.log(
        level,
        message,
        exc_info=exc_info,
        extra={
            "event_type": event_type,
            "structured_fields": fields,
            "otel_span": span,
        },
    )
