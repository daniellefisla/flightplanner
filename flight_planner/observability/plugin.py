"""Google ADK `BasePlugin` providing end-to-end tracing, structured JSON logging, and active PII redaction.

Registered at the `App` level (`App(plugins=[ObservabilityPlugin()])`), this plugin
automatically instruments EVERY agent, model call, and tool execution in the hierarchy:

1. **Active PII Redaction Guard**:
   - `on_user_message_callback`: Redacts PII & secrets (emails, SSNs, Luhn-valid credit
     cards, phone numbers, API keys/Bearer tokens) from incoming user messages BEFORE
     they enter session history or model prompts (controlled by `PII_REDACT_LLM_INPUTS`,
     enabled by default).
   - `before_model_callback`: Defense-in-depth scrub across `llm_request.contents`
     before outbound Gemini/Vertex AI requests.
2. **Custom OpenTelemetry Span Instrumentation**:
   - Creates explicit hierarchical spans (`flight_planner.agent.<name>`,
     `flight_planner.llm.call`, `flight_planner.tool.<name>`) with latency (`duration_ms`),
     token usage, intent-vs-outcome metadata, and PII redaction telemetry — without
     mutating `contextvars` across async generator boundaries.
3. **Structured JSON Logging**:
   - Emits trace-correlated Cloud Logging JSON events for every lifecycle phase.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode

from .logging import configure_structured_logging, log_event
from .redaction import pseudonymize_identifier, redact_data, redact_text
from .tracing import get_tracer, set_safe_span_attributes

logger = logging.getLogger("flight_planner.observability.plugin")


@dataclass
class _ActiveSpanEntry:
    span: Span
    started_at: float


def _is_pii_redaction_enabled(explicit: bool | None) -> bool:
    if explicit is not None:
        return explicit
    return os.getenv("PII_REDACT_LLM_INPUTS", "true").strip().lower() not in {
        "false",
        "0",
        "no",
        "off",
    }


def _redact_content_parts(content: types.Content) -> tuple[types.Content, list[str]]:
    """Return a copy of `types.Content` with text parts scrubbed for PII, plus matched categories."""
    if not content.parts:
        return content, []

    categories: set[str] = set()
    new_parts: list[types.Part] = []
    changed = False

    for part in content.parts:
        if part.text:
            res = redact_text(part.text)
            if res.redacted:
                changed = True
                categories.update(res.categories)
                new_parts.append(types.Part.from_text(text=res.text))
            else:
                new_parts.append(part)
        else:
            new_parts.append(part)

    if not changed:
        return content, []

    return types.Content(role=content.role, parts=new_parts), sorted(categories)


class ObservabilityPlugin(BasePlugin):
    """App-wide ADK plugin for custom OTel spans, structured JSON logging, and PII redaction."""

    def __init__(
        self,
        *,
        name: str = "flight_planner_observability",
        redact_llm_inputs: bool | None = None,
    ) -> None:
        super().__init__(name=name)
        configure_structured_logging()
        self._redact_llm_inputs = _is_pii_redaction_enabled(redact_llm_inputs)
        # Span stacks keyed by (invocation_id, scope_key) avoid async-generator contextvar leaks
        self._agent_spans: dict[str, list[_ActiveSpanEntry]] = {}
        self._model_spans: dict[str, list[_ActiveSpanEntry]] = {}
        self._tool_spans: dict[str, list[_ActiveSpanEntry]] = {}

    def _current_agent_span(self, invocation_id: str) -> Span | None:
        stack = self._agent_spans.get(invocation_id)
        return stack[-1].span if stack else None

    def _start_child_span(
        self,
        name: str,
        *,
        invocation_id: str,
        attributes: dict[str, Any],
    ) -> _ActiveSpanEntry:
        tracer = get_tracer()
        parent = self._current_agent_span(invocation_id) or trace.get_current_span()
        ctx = (
            trace.set_span_in_context(parent)
            if parent is not None and parent.get_span_context().is_valid
            else None
        )
        span = tracer.start_span(name, context=ctx)
        set_safe_span_attributes(span, attributes)
        return _ActiveSpanEntry(span=span, started_at=time.perf_counter())

    @staticmethod
    def _finish_span(
        entry: _ActiveSpanEntry,
        *,
        extra_attributes: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> float:
        duration_ms = round((time.perf_counter() - entry.started_at) * 1000.0, 2)
        attrs = {"flight_planner.duration_ms": duration_ms}
        if extra_attributes:
            attrs.update(extra_attributes)
        set_safe_span_attributes(entry.span, attrs)
        if error is not None:
            redacted_err = redact_text(str(error)).text
            entry.span.add_event(
                "exception",
                {
                    "exception.type": type(error).__name__,
                    "exception.message": redacted_err,
                },
            )
            entry.span.set_status(
                Status(StatusCode.ERROR, f"{type(error).__name__}: {redacted_err}")
            )
        else:
            entry.span.set_status(Status(StatusCode.OK))
        entry.span.end()
        return duration_ms

    # ------------------------------------------------------------------
    # Active PII Redaction on Incoming User Messages
    # ------------------------------------------------------------------

    async def on_user_message_callback(
        self,
        *,
        invocation_context: InvocationContext,
        user_message: types.Content,
    ) -> types.Content | None:
        if not self._redact_llm_inputs:
            return None

        redacted_content, categories = _redact_content_parts(user_message)
        if not categories:
            return None

        log_event(
            logger,
            logging.WARNING,
            "security.pii_redacted",
            "Redacted sensitive PII from incoming user message prior to session & model ingestion.",
            invocation_id=invocation_context.invocation_id,
            user_id=pseudonymize_identifier(invocation_context.user_id, prefix="USER"),
            categories=categories,
            stage="on_user_message",
        )
        return redacted_content

    # ------------------------------------------------------------------
    # Agent Lifecycle Spans
    # ------------------------------------------------------------------

    async def before_agent_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
    ) -> types.Content | None:
        inv_id = callback_context.invocation_id
        entry = self._start_child_span(
            f"flight_planner.agent.{agent.name}",
            invocation_id=inv_id,
            attributes={
                "agent.name": agent.name,
                "adk.invocation_id": inv_id,
                "adk.session_id": callback_context.session.id,
            },
        )
        self._agent_spans.setdefault(inv_id, []).append(entry)
        log_event(
            logger,
            logging.INFO,
            "agent.start",
            f"Agent '{agent.name}' started.",
            span=entry.span,
            agent_name=agent.name,
            invocation_id=inv_id,
            session_id=callback_context.session.id,
        )
        return None

    async def after_agent_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
    ) -> types.Content | None:
        inv_id = callback_context.invocation_id
        stack = self._agent_spans.get(inv_id)
        if stack:
            entry = stack.pop()
            if not stack:
                self._agent_spans.pop(inv_id, None)
            duration_ms = self._finish_span(entry, extra_attributes={"agent.outcome": "ok"})
            log_event(
                logger,
                logging.INFO,
                "agent.end",
                f"Agent '{agent.name}' completed.",
                span=entry.span,
                agent_name=agent.name,
                invocation_id=inv_id,
                duration_ms=duration_ms,
                outcome="ok",
            )
        return None

    async def on_agent_error_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
        error: Exception,
    ) -> None:
        inv_id = callback_context.invocation_id
        stack = self._agent_spans.get(inv_id)
        if stack:
            entry = stack.pop()
            if not stack:
                self._agent_spans.pop(inv_id, None)
            duration_ms = self._finish_span(
                entry,
                extra_attributes={"agent.outcome": "error"},
                error=error,
            )
            log_event(
                logger,
                logging.ERROR,
                "agent.error",
                f"Agent '{agent.name}' failed: {error}",
                span=entry.span,
                agent_name=agent.name,
                invocation_id=inv_id,
                duration_ms=duration_ms,
                error_type=type(error).__name__,
            )

    # ------------------------------------------------------------------
    # Model Lifecycle Spans + Defense-in-Depth Outbound PII Scrubbing
    # ------------------------------------------------------------------

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        inv_id = callback_context.invocation_id
        redacted_categories: set[str] = set()

        if self._redact_llm_inputs and llm_request.contents:
            scrubbed_contents: list[types.Content] = []
            for content in llm_request.contents:
                new_content, cats = _redact_content_parts(content)
                if cats:
                    redacted_categories.update(cats)
                scrubbed_contents.append(new_content)
            if redacted_categories:
                llm_request.contents = scrubbed_contents

        sorted_cats = sorted(redacted_categories)
        entry = self._start_child_span(
            "flight_planner.llm.call",
            invocation_id=inv_id,
            attributes={
                "llm.model": llm_request.model or "default",
                "llm.agent_name": callback_context.agent_name,
                "llm.message_count": len(llm_request.contents or []),
                "security.pii_redacted": bool(sorted_cats),
                "security.pii_categories": sorted_cats,
            },
        )
        self._model_spans.setdefault(inv_id, []).append(entry)

        if sorted_cats:
            log_event(
                logger,
                logging.WARNING,
                "security.pii_redacted",
                "Redacted PII from outbound LLM request contents.",
                span=entry.span,
                agent_name=callback_context.agent_name,
                categories=sorted_cats,
                stage="before_model",
            )

        log_event(
            logger,
            logging.INFO,
            "model.request",
            f"Sending LLM request for agent '{callback_context.agent_name}'.",
            span=entry.span,
            agent_name=callback_context.agent_name,
            model=llm_request.model or "default",
            message_count=len(llm_request.contents or []),
            pii_redacted=bool(sorted_cats),
        )
        return None

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        inv_id = callback_context.invocation_id
        stack = self._model_spans.get(inv_id)
        usage = getattr(llm_response, "usage_metadata", None)
        usage_attrs: dict[str, Any] = {"llm.outcome": "ok"}
        if usage is not None:
            if getattr(usage, "prompt_token_count", None) is not None:
                usage_attrs["llm.usage.prompt_tokens"] = usage.prompt_token_count
            if getattr(usage, "candidates_token_count", None) is not None:
                usage_attrs["llm.usage.candidates_tokens"] = usage.candidates_token_count
            if getattr(usage, "total_token_count", None) is not None:
                usage_attrs["llm.usage.total_tokens"] = usage.total_token_count

        if stack:
            entry = stack.pop()
            if not stack:
                self._model_spans.pop(inv_id, None)
            duration_ms = self._finish_span(entry, extra_attributes=usage_attrs)
            log_event(
                logger,
                logging.INFO,
                "model.response",
                f"Received LLM response for agent '{callback_context.agent_name}'.",
                span=entry.span,
                agent_name=callback_context.agent_name,
                duration_ms=duration_ms,
                **usage_attrs,
            )
        return None

    async def on_model_error_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
        error: Exception,
    ) -> LlmResponse | None:
        inv_id = callback_context.invocation_id
        stack = self._model_spans.get(inv_id)
        if stack:
            entry = stack.pop()
            if not stack:
                self._model_spans.pop(inv_id, None)
            duration_ms = self._finish_span(
                entry,
                extra_attributes={"llm.outcome": "error"},
                error=error,
            )
            log_event(
                logger,
                logging.ERROR,
                "model.error",
                f"LLM call failed for agent '{callback_context.agent_name}': {error}",
                span=entry.span,
                agent_name=callback_context.agent_name,
                duration_ms=duration_ms,
                error_type=type(error).__name__,
            )
        return None

    # ------------------------------------------------------------------
    # Tool Lifecycle Spans (Intent vs. Outcome)
    # ------------------------------------------------------------------

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        inv_id = tool_context.invocation_id
        redacted_args = redact_data(tool_args)
        entry = self._start_child_span(
            f"flight_planner.tool.{tool.name}",
            invocation_id=inv_id,
            attributes={
                "tool.name": tool.name,
                "tool.agent_name": tool_context.agent_name,
                "tool.arg_keys": sorted(tool_args.keys()),
                "tool.phase": "intent",
            },
        )
        self._tool_spans.setdefault(inv_id, []).append(entry)
        log_event(
            logger,
            logging.INFO,
            "tool.intent",
            f"Tool '{tool.name}' invoked by '{tool_context.agent_name}'.",
            span=entry.span,
            agent_name=tool_context.agent_name,
            tool_name=tool.name,
            args=redacted_args,
        )
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        inv_id = tool_context.invocation_id
        status_str = (
            str(result.get("status", "ok")) if isinstance(result, dict) else "ok"
        )
        stack = self._tool_spans.get(inv_id)
        if stack:
            entry = stack.pop()
            if not stack:
                self._tool_spans.pop(inv_id, None)
            duration_ms = self._finish_span(
                entry,
                extra_attributes={
                    "tool.phase": "outcome",
                    "tool.status": status_str,
                },
            )
            log_event(
                logger,
                logging.INFO,
                "tool.outcome",
                f"Tool '{tool.name}' completed with status='{status_str}'.",
                span=entry.span,
                agent_name=tool_context.agent_name,
                tool_name=tool.name,
                status=status_str,
                duration_ms=duration_ms,
            )
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        inv_id = tool_context.invocation_id
        stack = self._tool_spans.get(inv_id)
        if stack:
            entry = stack.pop()
            if not stack:
                self._tool_spans.pop(inv_id, None)
            duration_ms = self._finish_span(
                entry,
                extra_attributes={
                    "tool.phase": "outcome",
                    "tool.status": "error",
                },
                error=error,
            )
            log_event(
                logger,
                logging.ERROR,
                "tool.error",
                f"Tool '{tool.name}' raised {type(error).__name__}: {error}",
                span=entry.span,
                agent_name=tool_context.agent_name,
                tool_name=tool.name,
                duration_ms=duration_ms,
                error_type=type(error).__name__,
            )
        return None
