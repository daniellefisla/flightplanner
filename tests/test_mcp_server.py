"""End-to-end stdio MCP integration test using ADK's real `McpToolset`.

Spawns our bundled Python Aviation Weather & ATIS MCP server over `stdio`,
connects Google ADK's `McpToolset` to it, verifies all 6 MCP tools and their
schemas are discovered cleanly, and tears down the subprocess cleanly.
Requires NO internet access and NO Gemini API key.
"""

from __future__ import annotations

from flight_planner.sub_agents.weather_agent import create_weather_mcp_toolset


EXPECTED_MCP_TOOLS = {
    "get_live_metar",
    "get_live_taf",
    "get_live_atis",
    "get_airport_and_hazards",
    "cross_check_simbrief_weather",
    "evaluate_flight_weather",
}


async def test_adk_mcp_toolset_discovers_all_aviation_weather_tools():
    toolset = create_weather_mcp_toolset(timeout=15.0)
    try:
        tools = await toolset.get_tools()
        discovered_names = {t.name for t in tools}
        assert EXPECTED_MCP_TOOLS.issubset(discovered_names), (
            f"Missing expected MCP tools: {EXPECTED_MCP_TOOLS - discovered_names}"
        )
        # Verify each discovered MCP tool builds a valid Gemini FunctionDeclaration
        for tool in tools:
            decl = tool._get_declaration()
            assert decl is not None
            assert decl.name == tool.name
            assert decl.description
    finally:
        await toolset.close()
