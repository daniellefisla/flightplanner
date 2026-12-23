"""Root ADK Coordinator (`flight_dispatcher_agent`) and `App` definition.

This module is the official ADK discovery entrypoint (`flight_planner/agent.py`):
- `adk web .` and `adk run flight_planner` automatically import `root_agent` and `app`.

Architecture (Coordinator + 2 Specialist Sub-Agents):
    flight_dispatcher_agent (root_agent)
    ├── weather_briefing_agent  (connected via ADK `McpToolset` to local Python MCP server)
    └── simbrief_ops_agent      (custom Python tools + ToolContext state + SQLite + Artifacts)
"""

from __future__ import annotations

from typing import Any

from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.apps.base_events_summarizer import BaseEventsSummarizer
from google.adk.tools import load_memory, preload_memory

from .callbacks import audit_after_tool_callback, audit_before_tool_callback
from .config import APP_NAME, SIM_ONLY_DISCLAIMER, get_model_for_role
from .memory import (
    MemoryConsolidationPlugin,
    build_compaction_config,
    build_context_cache_config,
)
from .model_routing import ModelRoutingPlugin, ModelRoutingPolicy
from .observability import (
    ObservabilityPlugin,
    configure_structured_logging,
    configure_tracing,
)
from .storage import FlightHistoryStore
from .sub_agents.simbrief_agent import create_simbrief_ops_agent
from .sub_agents.weather_agent import create_weather_briefing_agent
from .tools.simbrief_tools import (
    get_pilot_memory_profile,
    plan_flight_assumptions,
    set_simbrief_user_id,
)

# Initialize structured JSON logging (to stderr) and custom OpenTelemetry tracer provider
configure_structured_logging()
configure_tracing()

COORDINATOR_INSTRUCTION = f"""You are the **Chief Flight Dispatcher** (`flight_dispatcher_agent`) for an interactive MSFS2024 Flight Planning assistant built with Google ADK.

{SIM_ONLY_DISCLAIMER}

### Session State Snapshot
- SimBrief Pilot ID / Username: `{{user:simbrief_user_id?}}`
- Last Loaded SimBrief OFP: `{{last_ofp?}}`
- Pending SimBrief Generation `static_id`: `{{pending_dispatch_static_id?}}`

### Your Sub-Agent Team
1. **`weather_briefing_agent`** (Live Weather & ATIS via MCP):
   - Delegate here for live NOAA METAR/TAF/PIREP/SIGMET lookups, FAA D-ATIS / VATSIM ATIS checks, VMC vs IMC evaluation, FAA 1-2-3 IFR alternate checks, wind-based runway recommendations, and cross-checking SimBrief weather against live ATIS/METAR.
2. **`simbrief_ops_agent`** (SimBrief Operations & Artifacts):
   - Delegate here to fetch the latest SimBrief flight, fetch a flight by `static_id`, list local tracked flight history, generate pre-filled SimBrief create or edit URLs (HITL), or download OFPs as **PDF**, **TXT kneeboard**, or **MSFS2024 `.pln`**.

### Guided "Create a New Flight" Workflow
When the pilot wants to create a new flight plan:
1. **Gather missing essentials conversationally** (ask concise, friendly questions for anything not yet provided):
   - Origin airport (4-letter ICAO, e.g., `KORD`)
   - Destination airport (4-letter ICAO, e.g., `KSFO`)
   - Flight rules: **IFR** or **VFR**
   - Aircraft ICAO type (e.g., `A20N`, `B738`, `C172`, `TBM9`) — offer a sensible suggestion if they are unsure.
   - Optional preferences: cruising altitude, callsign, extra fuel, or specific alternate.
2. **Check Live Weather & ATIS first**:
   - Transfer to `weather_briefing_agent` to check live METAR/TAF/ATIS at origin & destination.
   - If the user asked for **VFR** but live conditions are **IFR/LIFR**, warn them immediately and ask whether they prefer switching to IFR or proceeding with sim custom weather.
   - For **IFR**, use the weather sub-agent's **FAA 1-2-3 rule** evaluation to decide whether an alternate is required.
3. **Apply & Explain Planning Assumptions**:
   - Use `plan_flight_assumptions` so fuel reserves (45 min IFR / 30 min Day VFR / 45 min Night VFR), contingency fuel (5% IFR), alternate choice, and VFR `route=DCT` defaults are transparent.
4. **Human-in-the-Loop (HITL) SimBrief Generation**:
   - Transfer to `simbrief_ops_agent` to call `build_dispatch_url` and present the clickable pre-filled SimBrief link.
   - Remind the pilot to click **Generate Flight** in SimBrief and then tell you when ready so `simbrief_ops_agent` can pull the generated OFP by `static_id` and download PDF / TXT / MSFS2024 `.pln`.

### Style, Memory & Safety Rules
- Use `load_memory` and `get_pilot_memory_profile` when the pilot asks about past preferences, usual aircraft, home hub airports, or previous sessions (relevant memories are also preloaded automatically).
- Always include a brief reminder on new flight plans and briefings that this is for **MSFS2024 flight simulation only** (never real-world navigation).
- Be concise, structured, and pilot-friendly (use clear tables/bullets for fuel, route, runways, and weather).
"""


def create_flight_dispatcher_agent(
    *,
    model: Any | None = None,
    coordinator_model: Any | None = None,
    specialist_model: Any | None = None,
    weather_tools: list[Any] | None = None,
    mcp_timeout: float = 15.0,
) -> LlmAgent:
    """Assemble the complete multi-agent hierarchy (`root_agent`) with tiered model routing.

    By default, assigns the **Pro** tier (`ADK_MODEL_PRO`) to the root coordinator
    for complex orchestration/regulatory reasoning and the **Flash** tier
    (`ADK_MODEL_FLASH`) to the specialist execution sub-agents (`weather_briefing_agent`
    and `simbrief_ops_agent`). Passing `model=` overrides all agents (convenient for
    injecting a `FakeLlm` in unit tests).
    """
    resolved_coordinator_model = (
        coordinator_model
        if coordinator_model is not None
        else (model if model is not None else get_model_for_role("coordinator"))
    )
    resolved_specialist_model = (
        specialist_model
        if specialist_model is not None
        else (model if model is not None else get_model_for_role("weather"))
    )
    resolved_simbrief_model = (
        specialist_model
        if specialist_model is not None
        else (model if model is not None else get_model_for_role("simbrief"))
    )

    weather_agent = create_weather_briefing_agent(
        model=resolved_specialist_model,
        tools=weather_tools,
        mcp_timeout=mcp_timeout,
    )
    simbrief_agent = create_simbrief_ops_agent(model=resolved_simbrief_model)

    return LlmAgent(
        name="flight_dispatcher_agent",
        model=resolved_coordinator_model,
        description=(
            "Chief MSFS2024 flight dispatcher that plans IFR/VFR flights, gathers "
            "pilot inputs, checks live weather & ATIS via MCP, and orchestrates "
            "SimBrief flight retrieval, HITL creation/editing, and PDF/TXT/.pln downloads."
        ),
        instruction=COORDINATOR_INSTRUCTION,
        tools=[
            set_simbrief_user_id,
            plan_flight_assumptions,
            get_pilot_memory_profile,
            preload_memory,
            load_memory,
        ],
        sub_agents=[weather_agent, simbrief_agent],
        before_tool_callback=audit_before_tool_callback,
        after_tool_callback=audit_after_tool_callback,
    )


def create_flight_planner_app(
    *,
    name: str = APP_NAME,
    model: Any | None = None,
    coordinator_model: Any | None = None,
    specialist_model: Any | None = None,
    weather_tools: list[Any] | None = None,
    mcp_timeout: float = 15.0,
    redact_llm_inputs: bool | None = None,
    compaction_interval: int | None = None,
    overlap_size: int | None = None,
    compaction_summarizer: BaseEventsSummarizer | None = None,
    enable_context_cache: bool | None = None,
    history_store: FlightHistoryStore | None = None,
    routing_policy: ModelRoutingPolicy | None = None,
    enable_dynamic_routing: bool | None = None,
) -> App:
    """Create an ADK `App` wired with strategic model routing, observability, context caching, compaction, and async memory consolidation."""
    agent = create_flight_dispatcher_agent(
        model=model,
        coordinator_model=coordinator_model,
        specialist_model=specialist_model,
        weather_tools=weather_tools,
        mcp_timeout=mcp_timeout,
    )
    resolved_policy = routing_policy or ModelRoutingPolicy.from_env(
        dynamic_routing_enabled=enable_dynamic_routing,
    )
    return App(
        name=name,
        root_agent=agent,
        events_compaction_config=build_compaction_config(
            compaction_interval=compaction_interval,
            overlap_size=overlap_size,
            summarizer=compaction_summarizer,
        ),
        context_cache_config=build_context_cache_config(enabled=enable_context_cache),
        # Order matters: ModelRoutingPlugin selects Flash vs. Pro BEFORE ObservabilityPlugin logs/traces the call.
        plugins=[
            ModelRoutingPlugin(policy=resolved_policy),
            ObservabilityPlugin(redact_llm_inputs=redact_llm_inputs),
            MemoryConsolidationPlugin(history_store=history_store),
        ],
    )


# Canonical ADK module-level exports discovered by `adk web`, `adk run`, `adk api_server`.
root_agent = create_flight_dispatcher_agent()
app = App(
    name=APP_NAME,
    root_agent=root_agent,
    events_compaction_config=build_compaction_config(),
    context_cache_config=build_context_cache_config(),
    plugins=[
        ModelRoutingPlugin(),
        ObservabilityPlugin(),
        MemoryConsolidationPlugin(),
    ],
)
