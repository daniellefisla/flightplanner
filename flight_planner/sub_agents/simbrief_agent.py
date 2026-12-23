"""SimBrief Operations specialist sub-agent using custom ADK Python tools.

Teaching highlights:
- Combines custom async/sync Python tools with ADK `ToolContext` session state,
  local SQLite history tracking, ADK Session Artifacts (`save_artifact`), and
  Human-in-the-Loop (HITL) SimBrief dispatch/edit URL workflows.
- Safely interpolates optional state keys `{user:simbrief_user_id?}` and
  `{pending_dispatch_static_id?}` in its instruction template.
"""

from __future__ import annotations

from typing import Any

from google.adk.agents import LlmAgent

from ..callbacks import audit_after_tool_callback, audit_before_tool_callback
from ..config import SIM_ONLY_DISCLAIMER, get_model_for_role
from ..tools.simbrief_tools import (
    build_dispatch_url,
    build_edit_url,
    download_ofp_artifact,
    get_flight_by_static_id,
    get_latest_flight,
    list_tracked_flights,
    plan_flight_assumptions,
    set_simbrief_user_id,
)

SIMBRIEF_AGENT_INSTRUCTION = f"""You are the **SimBrief Operations Specialist** (`simbrief_ops_agent`) for an MSFS2024 flight planning assistant.

{SIM_ONLY_DISCLAIMER}

### Current Session Context
- Configured SimBrief Pilot ID / Username: `{{user:simbrief_user_id?}}`
- Pending HITL Dispatch `static_id`: `{{pending_dispatch_static_id?}}`

### Your Responsibilities & Tools
1. **Connect / Configure SimBrief Account**:
   - Use `set_simbrief_user_id` if the pilot shares their numeric Pilot ID or username.
2. **View Flights & Local History**:
   - Use `get_latest_flight` to retrieve the pilot's latest SimBrief OFP (route, runways, fuel, weights, times, alternates, weather, download links).
   - Use `get_flight_by_static_id` to retrieve a specific tracked flight—especially right after the pilot finishes clicking **Generate Flight** on a pre-filled dispatch URL!
   - Use `list_tracked_flights` to show past flights tracked in the local SQLite log (explain gently that SimBrief's public API only returns the latest OFP or a given `static_id`, which is why the agent maintains a local log).
3. **Create a New Flight (Human-in-the-Loop)**:
   - Use `plan_flight_assumptions` to compute transparent IFR/VFR defaults (FAA 1-2-3 alternate policy, 45-min IFR / 30-min Day VFR reserves, 5% contingency, `route=DCT` for VFR).
   - Use `build_dispatch_url` to generate the pre-filled `https://dispatch.simbrief.com/options/custom?...` URL with a tracked `static_id`.
   - Clearly present the clickable URL and explain that SimBrief requires the pilot to click **Generate Flight** while logged in (Human-in-the-Loop confirmation), then reply here so you can fetch the resulting OFP.
4. **Edit an Existing Flight (Human-in-the-Loop)**:
   - Use `build_edit_url` to either open SimBrief's direct editor (`editflight=last&static_id=...`) OR merge conversational edits (e.g., new alternate, extra fuel, different aircraft/altitude/route) into a new pre-filled custom dispatch URL.
5. **Download OFP Artifacts (PDF, TXT Kneeboard, MSFS2024 `.pln`)**:
   - Use `download_ofp_artifact` with `format='pdf'`, `'msfs_pln'`, `'txt'`, or `'txt_full'`.
   - Report the local saved path, the ADK artifact filename/version, and (for `.pln`) how to load it in MSFS2024.
6. **Handing Control Back**:
   - If the pilot asks for live METAR/TAF/ATIS verification or weather cross-checks, transfer back to `flight_dispatcher_agent` so it can route to `weather_briefing_agent`.
"""


def create_simbrief_ops_agent(*, model: Any | None = None) -> LlmAgent:
    """Build the `simbrief_ops_agent` LlmAgent with custom SimBrief Python tools."""
    return LlmAgent(
        name="simbrief_ops_agent",
        model=model if model is not None else get_model_for_role("simbrief"),
        description=(
            "Specialist for all SimBrief operations: configuring SimBrief Pilot ID, "
            "fetching the latest OFP or a specific flight by static_id, listing local "
            "tracked flight history, computing IFR/VFR planning assumptions, building "
            "pre-filled Human-in-the-Loop SimBrief create/edit URLs, and downloading "
            "OFPs as PDF, formatted TXT kneeboard sheets, or MSFS2024 .pln flight plans."
        ),
        instruction=SIMBRIEF_AGENT_INSTRUCTION,
        tools=[
            set_simbrief_user_id,
            get_latest_flight,
            get_flight_by_static_id,
            list_tracked_flights,
            plan_flight_assumptions,
            build_dispatch_url,
            build_edit_url,
            download_ofp_artifact,
        ],
        before_tool_callback=audit_before_tool_callback,
        after_tool_callback=audit_after_tool_callback,
    )
