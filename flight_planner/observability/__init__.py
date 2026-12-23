"""Observability package: structured JSON logging, OpenTelemetry spans, and active PII redaction."""

from .logging import StructuredJsonFormatter, configure_structured_logging, log_event
from .plugin import ObservabilityPlugin
from .redaction import RedactionResult, pseudonymize_identifier, redact_data, redact_text
from .tracing import configure_tracing, get_tracer, start_custom_span

__all__ = [
    "ObservabilityPlugin",
    "RedactionResult",
    "StructuredJsonFormatter",
    "configure_structured_logging",
    "configure_tracing",
    "get_tracer",
    "log_event",
    "pseudonymize_identifier",
    "redact_data",
    "redact_text",
    "start_custom_span",
]
