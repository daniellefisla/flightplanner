"""Google ADK Python function tools for SimBrief dispatch, history, and artifacts.

Teaching highlights demonstrated in this module:
1. **Tool schema generation**: Function names, type hints, and Google-style docstrings
   become the JSON schema Gemini sees.
2. **ADK `ToolContext` injection**: Parameters annotated with `ToolContext` are
   automatically injected by ADK and hidden from the model's parameter schema.
3. **Scoped session state**:
   - `user:simbrief_user_id` persists the pilot's SimBrief ID across sessions.
   - `last_ofp` shares the latest SimBrief summary with sibling sub-agents (such as
     `weather_briefing_agent` for live ATIS cross-checks).
   - `pending_dispatch_static_id` connects the HITL pre-filled URL step with the
     subsequent "I generated it, fetch my flight" turn.
4. **ADK Artifacts (`tool_context.save_artifact`)**: Downloaded PDFs, MSFS2024 `.pln`
   files, and `.txt` kneeboards are saved both to disk AND as versioned ADK session
   artifacts so they appear directly in the `adk web` UI.
"""

from __future__ import annotations

import logging
import re
from html import unescape
from pathlib import Path
from typing import Any, Literal

from google.adk.tools import ToolContext
from google.genai import types
from pydantic import ValidationError

from ..config import (
    SIM_ONLY_DISCLAIMER,
    get_default_simbrief_id,
    get_downloads_dir,
    get_history_db_path,
)
from ..models import FlightPlanRequest, SimBriefOFP
from ..observability.logging import log_event
from ..planning import compute_flight_assumptions, render_kneeboard_txt
from ..services.simbrief_client import (
    SimBriefClient,
    SimBriefError,
    build_simbrief_dispatch_url,
    build_simbrief_edit_url,
    parse_simbrief_ofp,
)
from ..storage import FlightHistoryStore

logger = logging.getLogger("flight_planner.tools.simbrief_tools")

# Injectable runtime dependencies (overridable in tests via `configure_tool_dependencies`).
_simbrief_client: SimBriefClient | None = None
_history_store: FlightHistoryStore | None = None
_downloads_dir_override: Path | None = None


def configure_tool_dependencies(
    *,
    simbrief_client: SimBriefClient | None = None,
    history_store: FlightHistoryStore | None = None,
    downloads_dir: Path | None = None,
) -> None:
    """Override runtime client/storage/downloads paths (primarily for unit testing)."""
    global _simbrief_client, _history_store, _downloads_dir_override
    _simbrief_client = simbrief_client
    _history_store = history_store
    _downloads_dir_override = downloads_dir


def _get_client() -> SimBriefClient:
    return _simbrief_client or SimBriefClient()


def _get_store() -> FlightHistoryStore:
    return _history_store or FlightHistoryStore(get_history_db_path())


def _get_downloads_dir(custom_dir: str = "") -> Path:
    if custom_dir and custom_dir.strip():
        target = Path(custom_dir).expanduser().resolve()
    elif _downloads_dir_override is not None:
        target = _downloads_dir_override
    else:
        target = get_downloads_dir()
    target.mkdir(parents=True, exist_ok=True)
    return target


def _resolve_simbrief_id(
    simbrief_id: str,
    tool_context: ToolContext | None = None,
) -> str | None:
    """Resolve SimBrief Pilot ID from explicit argument -> session state -> `.env`."""
    if simbrief_id and simbrief_id.strip():
        resolved = simbrief_id.strip()
        if tool_context is not None:
            tool_context.state["user:simbrief_user_id"] = resolved
        return resolved

    if tool_context is not None:
        from_state = str(tool_context.state.get("user:simbrief_user_id", "")).strip()
        if from_state:
            return from_state

    from_env = get_default_simbrief_id()
    if from_env and tool_context is not None:
        tool_context.state["user:simbrief_user_id"] = from_env
    return from_env


def _summarize_ofp_for_state(ofp: SimBriefOFP) -> dict[str, Any]:
    """Build a compact, JSON-serializable OFP summary for ADK session state."""
    return {
        "ofp_id": ofp.ofp_id,
        "static_id": ofp.static_id,
        "simbrief_user_id": ofp.simbrief_user_id,
        "callsign": ofp.callsign,
        "aircraft_icao": ofp.aircraft_icao,
        "aircraft_name": ofp.aircraft_name,
        "flight_rules": "VFR" if ofp.flight_rules.upper() == "V" else "IFR",
        "origin": ofp.origin.icao_code,
        "origin_runway": ofp.origin.planned_runway,
        "origin_metar": ofp.origin.metar,
        "destination": ofp.destination.icao_code,
        "destination_runway": ofp.destination.planned_runway,
        "destination_metar": ofp.destination.metar,
        "alternates": [a.icao_code for a in ofp.alternates if a.icao_code],
        "route": ofp.route,
        "initial_altitude_ft": ofp.initial_altitude_ft,
        "route_distance_nm": ofp.route_distance_nm,
        "est_time_enroute_hm": ofp.times.est_time_enroute_hm,
        "units": ofp.units,
        "plan_ramp_fuel": ofp.fuel.plan_ramp,
        "extra_fuel": ofp.fuel.extra,
        "reserve_fuel": ofp.fuel.reserve,
        "airac_cycle": ofp.airac_cycle,
        "downloads": ofp.downloads.model_dump(),
    }


def _strip_html_to_text(html_content: str) -> str:
    """Convert SimBrief HTML OFP text to clean plain text."""
    text = re.sub(r"(?i)<br\s*/?>", "\n", html_content)
    text = re.sub(r"(?i)</(p|div|tr|h[1-6]|pre)>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = unescape(text)
    lines = [line.rstrip() for line in text.splitlines()]
    return "\n".join(lines).strip() + "\n"


def _sanitize_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def set_simbrief_user_id(simbrief_id: str, tool_context: ToolContext) -> dict[str, Any]:
    """Save the pilot's SimBrief Pilot ID (numeric) or username in session state.

    Args:
        simbrief_id: Numeric SimBrief Pilot ID (e.g. '123456') or SimBrief username.

    Returns:
        Confirmation dictionary with the stored SimBrief identifier.
    """
    cleaned = simbrief_id.strip()
    if not cleaned:
        return {
            "status": "error",
            "message": "Please provide a non-empty SimBrief Pilot ID or username.",
        }
    tool_context.state["user:simbrief_user_id"] = cleaned
    id_type = "numeric_userid" if cleaned.isdigit() else "username"
    return {
        "status": "success",
        "simbrief_user_id": cleaned,
        "id_type": id_type,
        "message": f"Saved SimBrief {id_type} '{cleaned}' for this session.",
    }


async def get_latest_flight(
    tool_context: ToolContext,
    simbrief_id: str = "",
) -> dict[str, Any]:
    """Fetch the pilot's latest Operational Flight Plan (OFP) from SimBrief.

    Also records the flight in the local SQLite history log and stores a compact
    summary in session state (`last_ofp`) so the weather sub-agent can cross-check
    SimBrief's weather against live METAR/ATIS.

    Args:
        simbrief_id: Optional SimBrief Pilot ID or username. If omitted, uses the
            ID stored in session state or `SIMBRIEF_USER_ID` from `.env`.

    Returns:
        Parsed OFP summary (route, fuel, weights, times, weather, alternates,
        navlog count, and direct download URLs).
    """
    resolved_id = _resolve_simbrief_id(simbrief_id, tool_context)
    if not resolved_id:
        return {
            "status": "needs_simbrief_id",
            "message": (
                "No SimBrief Pilot ID is configured yet. Please provide your numeric "
                "SimBrief Pilot ID (found in SimBrief Account Settings) or username."
            ),
        }

    client = _get_client()
    store = _get_store()
    try:
        ofp, raw_payload = await client.fetch_ofp(resolved_id)
    except (SimBriefError, Exception) as exc:
        return {
            "status": "error",
            "message": f"Unable to fetch latest SimBrief flight plan: {exc}",
        }

    tracked = store.record_fetched_ofp(ofp, raw_payload=raw_payload)
    summary = _summarize_ofp_for_state(ofp)
    tool_context.state["last_ofp"] = summary

    return {
        "status": "success",
        "source": "simbrief_live",
        "tracked_record_id": tracked.id,
        "ofp": {
            **summary,
            "fuel": ofp.fuel.model_dump(),
            "weights": ofp.weights.model_dump(),
            "times": ofp.times.model_dump(),
            "origin_details": ofp.origin.model_dump(),
            "destination_details": ofp.destination.model_dump(),
            "alternate_details": [a.model_dump() for a in ofp.alternates],
            "navlog_waypoint_count": len(ofp.navlog),
            "atc_flightplan_text": ofp.atc_flightplan_text,
        },
        "disclaimer": SIM_ONLY_DISCLAIMER,
    }


async def get_flight_by_static_id(
    tool_context: ToolContext,
    static_id: str = "",
    simbrief_id: str = "",
) -> dict[str, Any]:
    """Fetch a specific SimBrief OFP by its `static_id` (or fall back to local cache).

    Use this after the user clicks Generate on a pre-filled SimBrief dispatch URL
    or when retrieving a previously tracked flight from local history.

    Args:
        static_id: SimBrief `static_id` to retrieve. If omitted, uses the most
            recent `pending_dispatch_static_id` from session state.
        simbrief_id: Optional SimBrief Pilot ID or username.

    Returns:
        Parsed OFP summary from SimBrief (or cached local snapshot if archived).
    """
    target_static_id = static_id.strip() or str(
        tool_context.state.get("pending_dispatch_static_id", "")
    ).strip()
    if not target_static_id:
        return {
            "status": "error",
            "message": (
                "No static_id provided and no pending dispatch flight exists in session state. "
                "Try `list_tracked_flights` or `get_latest_flight`."
            ),
        }

    resolved_id = _resolve_simbrief_id(simbrief_id, tool_context)
    store = _get_store()

    if resolved_id:
        client = _get_client()
        try:
            ofp, raw_payload = await client.fetch_ofp(
                resolved_id, static_id=target_static_id
            )
            if not ofp.static_id:
                ofp.static_id = target_static_id
            tracked = store.record_fetched_ofp(ofp, raw_payload=raw_payload)
            summary = _summarize_ofp_for_state(ofp)
            tool_context.state["last_ofp"] = summary
            if tool_context.state.get("pending_dispatch_static_id") == target_static_id:
                tool_context.state["pending_dispatch_static_id"] = ""
            return {
                "status": "success",
                "source": "simbrief_live",
                "tracked_record_id": tracked.id,
                "ofp": {
                    **summary,
                    "fuel": ofp.fuel.model_dump(),
                    "weights": ofp.weights.model_dump(),
                    "times": ofp.times.model_dump(),
                    "origin_details": ofp.origin.model_dump(),
                    "destination_details": ofp.destination.model_dump(),
                    "alternate_details": [a.model_dump() for a in ofp.alternates],
                    "navlog_waypoint_count": len(ofp.navlog),
                    "atc_flightplan_text": ofp.atc_flightplan_text,
                },
                "disclaimer": SIM_ONLY_DISCLAIMER,
            }
        except Exception as exc:
            log_event(
                logger,
                logging.INFO,
                "simbrief.static_id_cache_fallback",
                "Live fetch for static_id failed; checking local SQLite cache.",
                static_id=target_static_id,
                error=str(exc),
            )

    cached_payload = store.get_cached_ofp_payload(target_static_id)
    if cached_payload:
        try:
            ofp = (
                SimBriefOFP(**cached_payload)
                if "downloads" in cached_payload
                else parse_simbrief_ofp(cached_payload, simbrief_user_id=resolved_id or "")
            )
            summary = _summarize_ofp_for_state(ofp)
            tool_context.state["last_ofp"] = summary
            return {
                "status": "success",
                "source": "local_cache",
                "message": (
                    f"Retrieved archived local snapshot for static_id '{target_static_id}'."
                ),
                "ofp": {
                    **summary,
                    "fuel": ofp.fuel.model_dump(),
                    "weights": ofp.weights.model_dump(),
                    "times": ofp.times.model_dump(),
                },
                "disclaimer": SIM_ONLY_DISCLAIMER,
            }
        except Exception as exc:
            log_event(
                logger,
                logging.WARNING,
                "simbrief.cache_deserialize_error",
                "Failed to deserialize cached OFP payload.",
                static_id=target_static_id,
                error=str(exc),
            )

    return {
        "status": "not_found",
        "static_id": target_static_id,
        "message": (
            f"Could not find a generated OFP for static_id '{target_static_id}'. "
            "If you just opened the pre-filled SimBrief dispatch URL, make sure you "
            "clicked 'Generate Flight' in SimBrief first, then ask me to fetch it again."
        ),
    }


def list_tracked_flights(
    tool_context: ToolContext,
    limit: int = 20,
    simbrief_id: str = "",
) -> dict[str, Any]:
    """List past SimBrief flights recorded in the agent's local SQLite flight log.

    Args:
        limit: Maximum number of recent flights to return (1-100, default 20).
        simbrief_id: Optional SimBrief Pilot ID filter. Leave blank to show flights
            for the current user (or all tracked flights if none configured).

    Returns:
        List of tracked flights with `static_id`, `ofp_id`, route, status, and timestamps.
    """
    resolved_id = _resolve_simbrief_id(simbrief_id, tool_context)
    store = _get_store()
    flights = store.list_flights(simbrief_user_id=resolved_id, limit=limit)
    return {
        "status": "success",
        "simbrief_user_id": resolved_id,
        "count": len(flights),
        "flights": [f.model_dump() for f in flights],
        "note": (
            "SimBrief's public API only serves the latest OFP (or a specific static_id), "
            "so this local SQLite log tracks every flight you create or fetch through the agent."
        ),
    }


def get_pilot_memory_profile(
    tool_context: ToolContext,
    category: str = "",
) -> dict[str, Any]:
    """Retrieve consolidated long-term pilot preferences and flight habits from SQLite.

    Reads durable preferences (preferred aircraft, frequent departure/arrival airports,
    IFR/VFR preference, weight units, and recent routes) consolidated asynchronously
    in the background after previous sessions.

    Args:
        category: Optional category filter (e.g. 'aircraft', 'airport', 'flight_rules',
            'units', 'route'). Leave empty to return all consolidated preferences.

    Returns:
        Dictionary of consolidated pilot memories ordered by frequency and recency.
    """
    user_id = str(getattr(tool_context, "user_id", "") or "").strip()
    if not user_id and hasattr(tool_context, "_invocation_context"):
        user_id = str(getattr(tool_context._invocation_context, "user_id", "") or "").strip()
    user_id = user_id or _resolve_simbrief_id("", tool_context) or "default_pilot"

    store = _get_store()
    memories = store.list_pilot_memories(
        user_id=user_id,
        category=category.strip() or None,
    )
    return {
        "status": "success",
        "count": len(memories),
        "memories": memories,
        "note": (
            "These pilot preferences are consolidated asynchronously after each run "
            "by MemoryConsolidationPlugin and complement ADK's semantic memory bank."
        ),
    }


def plan_flight_assumptions(
    origin: str,
    destination: str,
    aircraft_type: str = "A20N",
    flight_rules: str = "IFR",
    alternate_required: bool | None = None,
    alternate_reason: str = "",
    alternate: str = "",
    cruising_altitude: str = "",
    contingency_pct: str = "",
    reserve_rule: str = "",
    added_fuel: int | None = None,
    route: str = "",
    night_vfr: bool = False,
) -> dict[str, Any]:
    """Compute realistic IFR or VFR SimBrief flight planning assumptions and defaults.

    Applies FAA 1-2-3 alternate heuristics, IFR (45 min) vs VFR (30/45 min) reserve
    fuel rules, contingency fuel %, and VFR `route=DCT` defaults for SimBrief.

    Args:
        origin: Departure airport 4-letter ICAO code (e.g. 'KJFK').
        destination: Arrival airport 4-letter ICAO code (e.g. 'KLAX').
        aircraft_type: Aircraft ICAO type code (e.g. 'A20N', 'B738', 'C172').
        flight_rules: 'IFR' or 'VFR'.
        alternate_required: Whether weather evaluation determined an IFR alternate is required.
        alternate_reason: Explanation from the weather sub-agent's FAA 1-2-3 check.
        alternate: Optional pilot-specified alternate ICAO code (e.g. 'KONT').
        cruising_altitude: Optional cruise altitude (e.g. 'FL360', '36000', '5500').
        contingency_pct: Optional contingency fuel percentage (e.g. '5', '3', '0').
        reserve_rule: Optional SimBrief reserve rule ('45', '30', 'auto', 'faa').
        added_fuel: Optional extra fuel weight (integer >= 0).
        route: Optional custom route string (e.g. 'DCT' or airways).
        night_vfr: Set True for Night VFR (uses 45-min reserve instead of 30-min).

    Returns:
        Structured assumptions with transparent explanations ready to confirm with the pilot.
    """
    rules_lit: Literal["IFR", "VFR"] = (
        "VFR" if flight_rules.strip().upper() == "VFR" else "IFR"
    )
    try:
        assumptions = compute_flight_assumptions(
            origin=origin,
            destination=destination,
            aircraft_type=aircraft_type,
            flight_rules=rules_lit,
            night_vfr=night_vfr,
            alternate_required=alternate_required,
            alternate_reason=alternate_reason or None,
            alternate=alternate or None,
            cruising_altitude=cruising_altitude or None,
            contingency_pct=contingency_pct if contingency_pct != "" else None,
            reserve_rule=reserve_rule or None,
            added_fuel=added_fuel,
            route=route or None,
        )
    except ValueError as exc:
        return {"status": "error", "message": str(exc)}

    return {
        "status": "success",
        "assumptions": assumptions.model_dump(),
    }


def build_dispatch_url(
    origin: str,
    destination: str,
    tool_context: ToolContext,
    aircraft_type: str = "A20N",
    flight_rules: str = "IFR",
    alternate: str = "",
    reserve_rule: str = "45",
    contingency_pct: str = "5",
    added_fuel: int | None = None,
    cruising_altitude: str = "",
    route: str = "",
    callsign: str = "",
    units: str = "LBS",
    static_id: str = "",
) -> dict[str, Any]:
    """Generate a pre-filled SimBrief custom dispatch URL for Human-in-the-Loop creation.

    Because SimBrief requires a logged-in browser session to generate an OFP, this
    tool builds an officially supported `dispatch.simbrief.com/options/custom?...`
    link, records the draft in the local SQLite log, and stores the `static_id` in
    session state so the agent can fetch the resulting OFP once the pilot clicks
    **Generate Flight** in SimBrief.

    Args:
        origin: Departure ICAO code (e.g. 'KORD').
        destination: Arrival ICAO code (e.g. 'KSFO').
        aircraft_type: Aircraft ICAO type code (e.g. 'A20N', 'B738', 'C172').
        flight_rules: 'IFR' or 'VFR'.
        alternate: Alternate airport ICAO code(s) (optional, e.g. 'KOAK').
        reserve_rule: SimBrief fuel reserve rule ('45', '30', 'auto', 'faa').
        contingency_pct: Contingency fuel percentage ('5', '3', '0').
        added_fuel: Optional extra fuel weight (in selected units).
        cruising_altitude: Optional cruise altitude (e.g. 'FL360', '5500', or ''/'AUTO').
        route: Optional route string (e.g. 'DCT' for VFR, or ''/'AUTO' for SimBrief IFR routing).
        callsign: Optional ATC callsign (e.g. 'UAL421' or 'N172SP').
        units: Weight units: 'LBS' or 'KGS'.
        static_id: Optional custom tracking ID; auto-generated if omitted.

    Returns:
        Pre-filled SimBrief URL, tracking `static_id`, parameters, and HITL next steps.
    """
    rules_lit: Literal["IFR", "VFR"] = (
        "VFR" if flight_rules.strip().upper() == "VFR" else "IFR"
    )
    units_lit: Literal["LBS", "KGS"] = "KGS" if units.strip().upper() == "KGS" else "LBS"

    # For VFR, default to `DCT` when route is blank (per SimBrief VFR best practice).
    effective_route = route.strip().upper()
    if rules_lit == "VFR" and not effective_route:
        effective_route = "DCT"

    try:
        req = FlightPlanRequest(
            origin=origin,
            destination=destination,
            aircraft_type=aircraft_type,
            flight_rules=rules_lit,
            alternate=alternate or None,
            reserve_rule=reserve_rule.strip() or ("30" if rules_lit == "VFR" else "45"),
            contingency_pct=contingency_pct.strip() if contingency_pct != "" else ("0" if rules_lit == "VFR" else "5"),
            added_fuel=added_fuel,
            cruising_altitude=cruising_altitude or None,
            route=effective_route or None,
            callsign=callsign or None,
            static_id=static_id or None,
            units=units_lit,
        )
    except ValidationError as exc:
        return {"status": "error", "message": f"Invalid flight plan parameters: {exc}"}

    url, resolved_static_id = build_simbrief_dispatch_url(req)
    simbrief_uid = _resolve_simbrief_id("", tool_context) or "unconfigured"

    store = _get_store()
    tracked = store.record_draft(
        simbrief_user_id=simbrief_uid,
        static_id=resolved_static_id,
        origin=req.origin,
        destination=req.destination,
        alternate=req.alternate or "",
        aircraft_icao=req.aircraft_type,
        flight_rules="V" if req.flight_rules == "VFR" else "I",
        route=req.route or "AUTO",
        initial_altitude=req.cruising_altitude or "AUTO",
        dispatch_url=url,
    )

    tool_context.state["pending_dispatch_static_id"] = resolved_static_id
    tool_context.state["pending_dispatch_url"] = url

    return {
        "status": "awaiting_human_generation",
        "dispatch_url": url,
        "static_id": resolved_static_id,
        "tracked_record_id": tracked.id,
        "parameters": req.model_dump(),
        "hitl_instructions": (
            "1. Click the pre-filled SimBrief dispatch URL above (log in with Navigraph if prompted).\n"
            "2. Review the pre-filled route, fuel, and alternate fields, then click 'Generate Flight'.\n"
            f"3. Once SimBrief finishes generating the OFP, reply here (e.g. 'Generated!') and I will "
            f"automatically fetch your new OFP using static_id `{resolved_static_id}`."
        ),
        "disclaimer": SIM_ONLY_DISCLAIMER,
    }


async def build_edit_url(
    tool_context: ToolContext,
    static_id: str = "",
    simbrief_id: str = "",
    new_alternate: str = "",
    new_aircraft_type: str = "",
    new_flight_rules: str = "",
    new_cruising_altitude: str = "",
    new_route: str = "",
    new_reserve_rule: str = "",
    new_contingency_pct: str = "",
    added_fuel: int | None = None,
    new_callsign: str = "",
) -> dict[str, Any]:
    """Build SimBrief edit URL(s) to modify an existing flight plan via HITL.

    Supports both SimBrief editing workflows:
    1. **Direct Browser Edit**: `https://www.simbrief.com/system/dispatch.php?editflight=last&static_id=...`
       to edit your flight directly inside SimBrief's dispatch form.
    2. **Conversational Pre-Filled Edit**: When any `new_*` override or `added_fuel`
       is provided, loads the current OFP, merges your requested edits, and returns a
       newly pre-filled `dispatch.simbrief.com/options/custom?...` URL for one-click
       re-generation.

    Args:
        static_id: Optional `static_id` of the flight to edit (defaults to last loaded OFP).
        simbrief_id: Optional SimBrief Pilot ID if we need to fetch the latest OFP first.
        new_alternate: Replacement alternate ICAO code (e.g. 'KSJC').
        new_aircraft_type: Replacement aircraft ICAO type (e.g. 'B738').
        new_flight_rules: Replacement rules ('IFR' or 'VFR').
        new_cruising_altitude: Replacement cruise altitude (e.g. 'FL340').
        new_route: Replacement route string.
        new_reserve_rule: Replacement reserve fuel rule (e.g. '45', 'auto').
        new_contingency_pct: Replacement contingency fuel percentage (e.g. '5').
        added_fuel: Extra fuel to add (integer >= 0).
        new_callsign: Replacement callsign.

    Returns:
        Direct edit URL, and (when overrides are given) a merged pre-filled custom URL
        plus a summary of applied changes.
    """
    last_ofp = tool_context.state.get("last_ofp")
    target_static_id = static_id.strip() or (
        str(last_ofp.get("static_id", "")).strip() if isinstance(last_ofp, dict) else ""
    )
    direct_edit_url = build_simbrief_edit_url(target_static_id or None)

    has_conversational_edits = any(
        [
            new_alternate.strip(),
            new_aircraft_type.strip(),
            new_flight_rules.strip(),
            new_cruising_altitude.strip(),
            new_route.strip(),
            new_reserve_rule.strip(),
            new_contingency_pct.strip(),
            added_fuel is not None,
            new_callsign.strip(),
        ]
    )

    if not has_conversational_edits:
        return {
            "status": "awaiting_human_edit",
            "direct_edit_url": direct_edit_url,
            "static_id": target_static_id or None,
            "hitl_instructions": (
                "Open the direct SimBrief edit link above to modify your flight plan in "
                "SimBrief and click 'Generate Flight'. When done, tell me to fetch the updated OFP."
            ),
            "disclaimer": SIM_ONLY_DISCLAIMER,
        }

    # Ensure we have the right base OFP to merge edits onto.
    base_summary: dict[str, Any] | None = None
    if static_id.strip():
        if isinstance(last_ofp, dict) and str(last_ofp.get("static_id", "")).strip() == static_id.strip():
            base_summary = last_ofp
        else:
            fetched_specific = await get_flight_by_static_id(
                tool_context=tool_context,
                static_id=static_id.strip(),
                simbrief_id=simbrief_id,
            )
            if fetched_specific.get("status") == "success":
                base_summary = tool_context.state.get("last_ofp")
    elif isinstance(last_ofp, dict):
        base_summary = last_ofp
    else:
        latest_res = await get_latest_flight(tool_context=tool_context, simbrief_id=simbrief_id)
        if latest_res.get("status") == "success":
            base_summary = tool_context.state.get("last_ofp")

    if not isinstance(base_summary, dict) or not base_summary.get("origin") or not base_summary.get("destination"):
        return {
            "status": "awaiting_human_edit",
            "direct_edit_url": direct_edit_url,
            "warning": (
                "Could not load an existing OFP to merge conversational edits automatically. "
                "Either fetch your latest flight first (`get_latest_flight`) or use the direct edit URL."
            ),
            "disclaimer": SIM_ONLY_DISCLAIMER,
        }

    orig = str(base_summary["origin"])
    dest = str(base_summary["destination"])
    current_altn = ",".join(base_summary.get("alternates") or [])
    merged_rules = new_flight_rules.strip().upper() or str(base_summary.get("flight_rules", "IFR"))
    merged_aircraft = new_aircraft_type.strip().upper() or str(base_summary.get("aircraft_icao", "A20N"))
    merged_altn = new_alternate.strip().upper() or current_altn
    merged_alt = new_cruising_altitude.strip().upper() or (
        str(base_summary["initial_altitude_ft"]) if base_summary.get("initial_altitude_ft") else ""
    )
    merged_route = new_route.strip().upper() or str(base_summary.get("route", ""))
    merged_callsign = new_callsign.strip().upper() or str(base_summary.get("callsign", ""))
    merged_units = str(base_summary.get("units", "LBS")).upper()

    prefilled = build_dispatch_url(
        origin=orig,
        destination=dest,
        tool_context=tool_context,
        aircraft_type=merged_aircraft,
        flight_rules=merged_rules,
        alternate=merged_altn,
        reserve_rule=new_reserve_rule.strip() or ("30" if merged_rules == "VFR" else "45"),
        contingency_pct=new_contingency_pct.strip() or ("0" if merged_rules == "VFR" else "5"),
        added_fuel=added_fuel if added_fuel is not None else base_summary.get("extra_fuel"),
        cruising_altitude=merged_alt,
        route=merged_route,
        callsign=merged_callsign,
        units=merged_units,
    )

    return {
        "status": "awaiting_human_edit",
        "direct_edit_url": direct_edit_url,
        "prefilled_edit_url": prefilled.get("dispatch_url"),
        "new_static_id": prefilled.get("static_id"),
        "merged_parameters": prefilled.get("parameters"),
        "hitl_instructions": (
            "Choose either option:\n"
            "- **Pre-filled Edit URL (Recommended)**: Click `prefilled_edit_url` with your "
            "requested changes already applied, then click 'Generate Flight'.\n"
            "- **Direct SimBrief Editor**: Click `direct_edit_url` to edit the original flight directly.\n"
            "When finished generating in SimBrief, tell me and I will fetch the updated OFP."
        ),
        "disclaimer": SIM_ONLY_DISCLAIMER,
    }


async def download_ofp_artifact(
    format: str,
    tool_context: ToolContext,
    simbrief_id: str = "",
    static_id: str = "",
    output_dir: str = "",
) -> dict[str, Any]:
    """Download a SimBrief OFP as PDF, MSFS2024 `.pln`, or formatted `.txt` kneeboard.

    Saves the downloaded/rendered file to disk AND stores it as a versioned Google ADK
    Session Artifact via `tool_context.save_artifact(...)`.

    Args:
        format: Desired output format: `'pdf'`, `'msfs_pln'` (or `'pln'`), `'txt'`
            (pilot kneeboard sheet), or `'txt_full'` (plain text stripped from SimBrief HTML).
        simbrief_id: Optional SimBrief Pilot ID or username.
        static_id: Optional `static_id` of a specific flight (defaults to latest OFP).
        output_dir: Optional directory on disk where the file will be saved (defaults to `./downloads`).

    Returns:
        Dictionary with local file path, ADK artifact name & version, size in bytes,
        and MSFS2024 import tips where applicable.
    """
    fmt = format.strip().lower()
    format_aliases = {
        "pdf": "pdf",
        "msfs_pln": "msfs_pln",
        "pln": "msfs_pln",
        "msfs": "msfs_pln",
        "msfs2024": "msfs_pln",
        "txt": "txt",
        "text": "txt",
        "kneeboard": "txt",
        "txt_full": "txt_full",
        "ofp_txt": "txt_full",
    }
    canonical_fmt = format_aliases.get(fmt)
    if not canonical_fmt:
        return {
            "status": "error",
            "message": (
                f"Unsupported format '{format}'. Supported formats are: "
                "'pdf', 'msfs_pln' (or 'pln'), 'txt' (kneeboard), and 'txt_full'."
            ),
        }

    resolved_id = _resolve_simbrief_id(simbrief_id, tool_context)
    if not resolved_id:
        return {
            "status": "needs_simbrief_id",
            "message": "Please set or provide your SimBrief Pilot ID before downloading.",
        }

    client = _get_client()
    store = _get_store()
    try:
        ofp, raw_payload = await client.fetch_ofp(
            resolved_id, static_id=static_id.strip() or None
        )
        store.record_fetched_ofp(ofp, raw_payload=raw_payload)
        tool_context.state["last_ofp"] = _summarize_ofp_for_state(ofp)
    except Exception as exc:
        return {
            "status": "error",
            "message": f"Unable to fetch OFP from SimBrief before downloading: {exc}",
        }

    tag = _sanitize_filename(
        f"{ofp.origin.icao_code or 'ORIG'}_{ofp.destination.icao_code or 'DEST'}_"
        f"{ofp.static_id or ofp.ofp_id or 'latest'}"
    )

    content_bytes: bytes
    mime_type: str
    filename: str
    extra_note = ""

    if canonical_fmt == "pdf":
        if not ofp.downloads.pdf_url:
            return {
                "status": "error",
                "message": "SimBrief OFP payload did not include a PDF download link.",
            }
        try:
            content_bytes = await client.download_binary(ofp.downloads.pdf_url)
        except Exception as exc:
            return {"status": "error", "message": f"Failed downloading PDF: {exc}"}
        mime_type = "application/pdf"
        filename = f"{tag}_OFP.pdf"

    elif canonical_fmt == "msfs_pln":
        if not ofp.downloads.msfs_pln_url:
            return {
                "status": "error",
                "message": (
                    "SimBrief OFP did not include an MSFS `.pln` download link. "
                    f"Available FMS formats: {sorted(ofp.downloads.available_fms_formats.keys())}"
                ),
            }
        try:
            content_bytes = await client.download_binary(ofp.downloads.msfs_pln_url)
        except Exception as exc:
            return {"status": "error", "message": f"Failed downloading MSFS .pln: {exc}"}
        mime_type = "application/xml"
        filename = f"{tag}.pln"
        extra_note = (
            "In MSFS2024: Open Free Flight -> EFB / Flight Planner -> Load/Save -> "
            "Load from PC and select this `.pln` file."
        )

    elif canonical_fmt == "txt_full" and ofp.plan_html:
        text_body = f"{SIM_ONLY_DISCLAIMER}\n\n{_strip_html_to_text(ofp.plan_html)}"
        content_bytes = text_body.encode("utf-8")
        mime_type = "text/plain"
        filename = f"{tag}_OFP_full.txt"

    else:
        kneeboard_text = render_kneeboard_txt(ofp)
        content_bytes = kneeboard_text.encode("utf-8")
        mime_type = "text/plain"
        filename = f"{tag}_kneeboard.txt"

    out_dir = _get_downloads_dir(output_dir)
    saved_path = out_dir / filename
    saved_path.write_bytes(content_bytes)

    artifact_version: int | None = None
    try:
        part = types.Part.from_bytes(data=content_bytes, mime_type=mime_type)
        artifact_version = await tool_context.save_artifact(filename, part)
    except Exception as exc:
        log_event(
            logger,
            logging.DEBUG,
            "adk.artifact_save_skipped",
            "Skipping ADK artifact save because artifact service is unavailable.",
            filename=filename,
            error=str(exc),
        )

    return {
        "status": "success",
        "format": canonical_fmt,
        "filename": filename,
        "saved_path": str(saved_path),
        "bytes_written": len(content_bytes),
        "mime_type": mime_type,
        "adk_artifact_saved": artifact_version is not None,
        "adk_artifact_version": artifact_version,
        "ofp_id": ofp.ofp_id,
        "static_id": ofp.static_id,
        "note": extra_note,
        "disclaimer": SIM_ONLY_DISCLAIMER,
    }
