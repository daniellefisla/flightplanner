"""ADK lifecycle callbacks for observability and tool auditing.

Teaching highlights:
- Demonstrates ADK's `before_tool_callback` and `after_tool_callback` hooks.
- Follows the ADK callback contract: return `None` to let normal execution
  proceed, or return a `dict` to override/short-circuit the tool call.
- Uses ADK's `temp:` state prefix (`temp:tool_audit`) so per-invocation audit
  entries never bloat persisted session state across turns.
"""

from __future__ import annotations

import logging
from typing import Any

from google.adk.tools import BaseTool, ToolContext

logger = logging.getLogger(__name__)


def audit_before_tool_callback(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
) -> dict[str, Any] | None:
    """Log each tool call and record it in invocation-scoped `temp:` state."""
    logger.info("Tool call starting: %s(%s)", tool.name, args)
    audit_log = list(tool_context.state.get("temp:tool_audit", []))
    audit_log.append({"tool": tool.name, "phase": "before", "arg_keys": sorted(args.keys())})
    tool_context.state["temp:tool_audit"] = audit_log
    return None


def audit_after_tool_callback(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
    tool_response: dict[str, Any],
) -> dict[str, Any] | None:
    """Record tool completion status without modifying the tool response."""
    status = (
        tool_response.get("status", "ok")
        if isinstance(tool_response, dict)
        else "ok"
    )
    logger.info("Tool call finished: %s -> status=%s", tool.name, status)
    audit_log = list(tool_context.state.get("temp:tool_audit", []))
    audit_log.append({"tool": tool.name, "phase": "after", "status": status})
    tool_context.state["temp:tool_audit"] = audit_log
    return None
