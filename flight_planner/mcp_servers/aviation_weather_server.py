"""Standalone Python MCP Server for Live Aviation Weather & ATIS.

Teaching highlights:
1. Demonstrates building a real Model Context Protocol (MCP) server in Python using
   the official `mcp` SDK (`MCPServer` in `mcp>=2.0`, with fallback to `FastMCP`
   for `mcp<2.0`).
2. Connects to free, zero-API-key aviation weather APIs:
   - NOAA Aviation Weather Center (`aviationweather.gov`) — METAR, TAF, PIREP, SIGMET, Airport info
   - FAA Digital ATIS (`datis.clowd.io`) — Real-world US D-ATIS
   - VATSIM Network ATIS (`data.vatsim.net/v3/afv-atis-data.json`) — Live global sim ATIS
3. Strict stdio hygiene: when running over `stdio`, ALL logging goes to `sys.stderr`
   so `stdout` carries exclusively valid JSON-RPC frames.

Run standalone:
    python -m flight_planner.mcp_servers.aviation_weather_server
"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Any

# Configure logging strictly to stderr BEFORE importing/running stdio MCP server.
logging.basicConfig(
    level=logging.WARNING,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

try:
    from mcp.server.mcpserver import MCPServer as _McpServerClass
except ImportError:  # pragma: no cover - compatibility with mcp 1.x
    from mcp.server.fastmcp import FastMCP as _McpServerClass  # type: ignore[no-redef]

from flight_planner.config import SIM_ONLY_DISCLAIMER
from flight_planner.services.weather_client import AviationWeatherClient

mcp = _McpServerClass(
    name="aviation-weather-atis",
    instructions=(
        "Provides live aviation weather (NOAA METAR, TAF, PIREP, SIGMET, airport runways) "
        "and live ATIS (FAA D-ATIS with automatic VATSIM ATIS and METAR fallback) for "
        "MSFS2024 flight simulation planning."
    ),
    log_level="WARNING",
)

_client = AviationWeatherClient()


@mcp.tool()
async def get_live_metar(icao_codes: str) -> dict[str, Any]:
    """Fetch live decoded METAR weather observations from NOAA aviationweather.gov.

    Args:
        icao_codes: Comma-separated 4-letter ICAO airport codes (e.g. 'KJFK,KLAX').

    Returns:
        Dictionary containing decoded METAR reports (flight category, wind,
        ceiling, visibility, altimeter, temperature, raw METAR text).
    """
    codes = [c.strip() for c in icao_codes.split(",") if c.strip()]
    reports = await _client.get_metar(codes)
    return {
        "requested": codes,
        "count": len(reports),
        "metars": [r.model_dump() for r in reports],
        "disclaimer": SIM_ONLY_DISCLAIMER,
    }


@mcp.tool()
async def get_live_taf(icao_codes: str) -> dict[str, Any]:
    """Fetch live decoded TAF terminal forecasts from NOAA aviationweather.gov.

    Args:
        icao_codes: Comma-separated 4-letter ICAO airport codes (e.g. 'KJFK,EGLL').

    Returns:
        Dictionary containing decoded TAF forecast periods and raw TAF text.
    """
    codes = [c.strip() for c in icao_codes.split(",") if c.strip()]
    reports = await _client.get_taf(codes)
    return {
        "requested": codes,
        "count": len(reports),
        "tafs": [r.model_dump() for r in reports],
        "disclaimer": SIM_ONLY_DISCLAIMER,
    }


@mcp.tool()
async def get_live_atis(icao_code: str) -> dict[str, Any]:
    """Fetch live ATIS for an airport (FAA D-ATIS -> VATSIM ATIS -> NOAA METAR fallback).

    Args:
        icao_code: 4-letter ICAO airport code (e.g. 'KJFK', 'KSFO', 'EGLL').

    Returns:
        Dictionary with active ATIS broadcasts, their source ('faa_datis',
        'vatsim_atis', or 'metar_fallback'), phonetic code letter, and full text.
    """
    broadcasts = await _client.get_best_atis(icao_code)
    return {
        "icao": icao_code.strip().upper(),
        "count": len(broadcasts),
        "broadcasts": [b.model_dump() for b in broadcasts],
        "disclaimer": SIM_ONLY_DISCLAIMER,
    }


@mcp.tool()
async def get_airport_and_hazards(icao_code: str, distance_nm: int = 100) -> dict[str, Any]:
    """Fetch airport metadata (runways, elevation) plus nearby PIREPs and active SIGMETs.

    Args:
        icao_code: 4-letter ICAO airport code (e.g. 'KDEN').
        distance_nm: Radius in nautical miles for nearby pilot reports (default 100).

    Returns:
        Dictionary with airport runway/elevation metadata, nearby PIREPs, and active SIGMETs.
    """
    airport = await _client.get_airport_info(icao_code)
    pireps = await _client.get_pireps(icao_code, distance_nm=distance_nm)
    sigmets = await _client.get_sigmets()
    return {
        "icao": icao_code.strip().upper(),
        "airport": airport,
        "nearby_pireps": pireps,
        "active_sigmets": sigmets,
        "disclaimer": SIM_ONLY_DISCLAIMER,
    }


@mcp.tool()
async def cross_check_simbrief_weather(
    icao_code: str, simbrief_metar: str = ""
) -> dict[str, Any]:
    """Cross-check a SimBrief OFP's bundled METAR against live NOAA METAR and live ATIS.

    Args:
        icao_code: 4-letter ICAO airport code.
        simbrief_metar: Raw METAR string from the SimBrief OFP (optional).

    Returns:
        Comparison showing whether SimBrief's weather still matches live conditions,
        plus any wind/altimeter discrepancies and live ATIS text.
    """
    return await _client.cross_check_simbrief_weather(icao_code, simbrief_metar)


@mcp.tool()
async def evaluate_flight_weather(
    origin_icao: str,
    destination_icao: str,
    flight_rules: str = "IFR",
    simbrief_orig_metar: str = "",
    simbrief_dest_metar: str = "",
) -> dict[str, Any]:
    """Run a complete pre-flight weather & ATIS evaluation for origin and destination.

    Checks live METAR, TAF, ATIS (FAA D-ATIS / VATSIM / METAR fallback), runway
    wind alignment, VMC vs IMC feasibility (especially for VFR), FAA 1-2-3 IFR
    alternate requirement, and optional cross-check against SimBrief weather.

    Args:
        origin_icao: Departure airport ICAO code (e.g. 'KORD').
        destination_icao: Arrival airport ICAO code (e.g. 'KSFO').
        flight_rules: 'IFR' or 'VFR'.
        simbrief_orig_metar: Optional SimBrief OFP origin METAR to cross-check.
        simbrief_dest_metar: Optional SimBrief OFP destination METAR to cross-check.

    Returns:
        Structured weather briefing, runway recommendations, VFR feasibility,
        FAA 1-2-3 alternate determination, and SimBrief weather discrepancies.
    """
    return await _client.evaluate_flight_weather(
        origin_icao=origin_icao,
        destination_icao=destination_icao,
        flight_rules=flight_rules,
        simbrief_orig_metar=simbrief_orig_metar,
        simbrief_dest_metar=simbrief_dest_metar,
    )


def main() -> None:
    """CLI entrypoint for launching the Aviation Weather MCP server."""
    parser = argparse.ArgumentParser(
        description="Aviation Weather & ATIS MCP Server (NOAA + FAA D-ATIS + VATSIM)."
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "sse", "streamable-http"),
        default="stdio",
        help="MCP transport protocol (default: stdio for local ADK McpToolset).",
    )
    args = parser.parse_args()
    mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
