"""MSFS2024 SimBrief & Aviation Weather Flight Planner — Google ADK Teaching Project.

Exposes the ``agent`` submodule so the ADK CLI tools (`adk web`, `adk run`,
`adk api_server`) automatically discover ``root_agent`` and ``app``.
"""

from . import agent

__all__ = ["agent"]
