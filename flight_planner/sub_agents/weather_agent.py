"""Weather & ATIS specialist sub-agent connected via Google ADK `McpToolset`.

Teaching highlights:
- Connects an ADK `LlmAgent` to a real Python MCP server over `stdio` using
  `McpToolset` + `StdioConnectionParams` + `StdioServerParameters`.
- Demonstrates reading optional shared session state (`{last_ofp?}`) populated by
  a sibling sub-agent (`simbrief_ops_agent`) without risking `KeyError`.
- Explicitly instructs the sub-agent to hand control back to `flight_dispatcher_agent`
  once the weather & ATIS briefing is complete.
"""

from __future__ import annotations

import os
import sys
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.tools.mcp_tool import McpToolset, StdioConnectionParams
from mcp import StdioServerParameters

from ..callbacks import audit_after_tool_callback, audit_before_tool_callback
from ..config import PROJECT_ROOT, SIM_ONLY_DISCLAIMER, get_model_for_role

WEATHER_AGENT_INSTRUCTION = f"""You are the **Weather & ATIS Briefing Specialist** (`weather_briefing_agent`) for an MSFS2024 flight planning assistant.

{SIM_ONLY_DISCLAIMER}

### Your Responsibilities
1. Retrieve live aviation weather using your Aviation Weather & ATIS MCP tools:
   - `get_live_metar`: Live NOAA METARs (wind, ceiling, visibility, flight category VFR/MVFR/IFR/LIFR, altimeter).
   - `get_live_taf`: Live NOAA Terminal Aerodrome Forecasts.
   - `get_live_atis`: Live ATIS using FAA D-ATIS (`datis.clowd.io`) for major US airports, with automatic fallback to live VATSIM ATIS (`data.vatsim.net`) and then NOAA METAR for international or smaller GA fields.
   - `get_airport_and_hazards`: Airport runway layouts, nearby PIREPs, and active SIGMETs.
   - `cross_check_simbrief_weather`: Compare a SimBrief OFP's bundled METAR against live METAR/ATIS.
   - `evaluate_flight_weather`: Complete departure + arrival weather check, VMC vs IMC evaluation, FAA 1-2-3 IFR alternate determination, and wind-aligned runway recommendations.
2. **Cross-Checking SimBrief Weather**:
   - Currently loaded SimBrief OFP in session state (may be empty): `{{last_ofp?}}`
   - When asked to verify or cross-check the current flight plan's weather, pass the SimBrief origin/destination METARs from `last_ofp` into `cross_check_simbrief_weather` or `evaluate_flight_weather` and clearly highlight any wind, runway, or altimeter changes!
3. **VFR Safety Check**:
   - If the pilot wants to fly VFR, explicitly check whether both departure and destination are VMC (`VFR`). If either is `IFR`/`LIFR` (or `MVFR`), clearly warn the pilot and suggest switching to IFR.
4. **IFR Alternate Guidance**:
   - Report the FAA 1-2-3 rule determination clearly (whether ceiling < 2,000 ft or visibility < 3 SM requires an alternate).
5. **Geographic ATIS Transparency**:
   - Always state which ATIS source was used (`FAA D-ATIS`, `VATSIM Live ATIS`, or `NOAA METAR fallback`) and mention the ATIS phonetic code (e.g., Information Bravo) when available.
6. **Handing Control Back**:
   - Once you have delivered a concise, structured weather & ATIS briefing, transfer back to `flight_dispatcher_agent` if the pilot still needs to create, edit, or download a SimBrief flight plan.
"""


def create_weather_mcp_toolset(*, timeout: float = 15.0) -> McpToolset:
    """Create the ADK `McpToolset` pointing to the bundled Aviation Weather MCP server."""
    env = dict(os.environ)
    existing_pythonpath = env.get("PYTHONPATH", "")
    root_str = str(PROJECT_ROOT)
    env["PYTHONPATH"] = (
        f"{root_str}{os.pathsep}{existing_pythonpath}"
        if existing_pythonpath
        else root_str
    )

    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "flight_planner.mcp_servers.aviation_weather_server"],
        cwd=root_str,
        env=env,
    )
    return McpToolset(
        connection_params=StdioConnectionParams(
            server_params=server_params,
            timeout=timeout,
        )
    )


def create_weather_briefing_agent(
    *,
    model: Any | None = None,
    tools: list[Any] | None = None,
    mcp_timeout: float = 15.0,
) -> LlmAgent:
    """Build the `weather_briefing_agent` LlmAgent.

    Args:
        model: Optional model name or `BaseLlm` instance (defaults to `get_model_name()`).
        tools: Optional custom tool list override (useful in unit tests with `FakeLlm`).
            When omitted, attaches the live `McpToolset` for the Aviation Weather MCP server.
        mcp_timeout: Stdio MCP startup/call timeout in seconds.
    """
    resolved_tools = tools if tools is not None else [create_weather_mcp_toolset(timeout=mcp_timeout)]
    return LlmAgent(
        name="weather_briefing_agent",
        model=model if model is not None else get_model_for_role("weather"),
        description=(
            "Specialist for live aviation weather and ATIS: fetches NOAA METAR, TAF, "
            "PIREPs, SIGMETs, airport runways, real-world FAA D-ATIS and VATSIM ATIS, "
            "evaluates VMC vs IMC for VFR safety, applies the FAA 1-2-3 rule for IFR "
            "alternates, and cross-checks SimBrief OFP weather against live ATIS/METAR."
        ),
        instruction=WEATHER_AGENT_INSTRUCTION,
        tools=resolved_tools,
        before_tool_callback=audit_before_tool_callback,
        after_tool_callback=audit_after_tool_callback,
    )
