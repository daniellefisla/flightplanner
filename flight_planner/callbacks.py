"""ADK lifecycle callbacks for PII-safe intent-vs-outcome auditing and structured JSON logging.

Teaching highlights:
- Demonstrates ADK's `before_tool_callback` and `after_tool_callback` hooks alongside
  the app-wide `ObservabilityPlugin` (`flight_planner/observability/plugin.py`).
- Follows the ADK callback contract: return `None` to let normal execution
  proceed, or return a `dict` to override/short-circuit the tool call.
- Scrubs arguments through `redact_data()` before writing to invocation-scoped
  `temp:tool_audit` state or emitting structured JSON logs.
"""

from __future__ import annotations

import logging
from typing import Any

from google.adk.tools import BaseTool, ToolContext

from .observability.logging import log_event
from .observability.redaction import redact_data

logger = logging.getLogger("flight_planner.callbacks")


def audit_before_tool_callback(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
) -> dict[str, Any] | None:
    """Log PII-redacted tool intent and record it in invocation-scoped `temp:` state."""
    safe_args = redact_data(args)
    log_event(
        logger,
        logging.INFO,
        "callback.tool.intent",
        f"Tool callback starting: {tool.name}",
        tool_name=tool.name,
        arg_keys=sorted(args.keys()),
        args=safe_args,
    )
    audit_log = list(tool_context.state.get("temp:tool_audit", []))
    audit_log.append(
        {
            "tool": tool.name,
            "phase": "before",
            "arg_keys": sorted(args.keys()),
            "redacted_args": safe_args,
        }
    )
    tool_context.state["temp:tool_audit"] = audit_log
    return None


def audit_after_tool_callback(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
    tool_response: dict[str, Any],
) -> dict[str, Any] | None:
    """Record tool outcome status without modifying the tool response."""
    status = (
        tool_response.get("status", "ok")
        if isinstance(tool_response, dict)
        else "ok"
    )
    log_event(
        logger,
        logging.INFO,
        "callback.tool.outcome",
        f"Tool callback finished: {tool.name}",
        tool_name=tool.name,
        status=status,
    )
    audit_log = list(tool_context.state.get("temp:tool_audit", []))
    audit_log.append({"tool": tool.name, "phase": "after", "status": status})
    tool_context.state["temp:tool_audit"] = audit_log
    return None
