"""End-to-end Google ADK multi-agent tests using `InMemoryRunner` and `FakeLlm`.

Teaching highlights:
- Demonstrates how to test ADK multi-agent hierarchies, tool calls, sub-agent
  transfers (`transfer_to_agent`), callbacks, session state, and ADK Artifacts
  deterministically in pytest with ZERO network calls and ZERO Gemini API keys.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
from google.adk.apps import App
from google.adk.cli.utils.agent_loader import AgentLoader
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import InMemoryRunner
from google.adk.tools.mcp_tool import McpToolset
from google.genai import types

from flight_planner.agent import app as production_app
from flight_planner.agent import create_flight_dispatcher_agent, root_agent
from flight_planner.services.simbrief_client import SimBriefClient
from flight_planner.storage import FlightHistoryStore
from flight_planner.tools.simbrief_tools import configure_tool_dependencies


class ScriptedFakeLlm(BaseLlm):
    """Deterministic `BaseLlm` subclass that replays scripted model responses."""

    model: str = "fake-gemini"

    def __init__(self, responses: list[types.Content]) -> None:
        super().__init__(model="fake-gemini")
        self._responses = list(responses)

    async def generate_content_async(self, llm_request, stream: bool = False):
        if not self._responses:
            content = types.Content(
                role="model",
                parts=[types.Part.from_text(text="(end of scripted responses)")],
            )
        else:
            content = self._responses.pop(0)
        yield LlmResponse(content=content)


def _fn_call(name: str, args: dict[str, Any]) -> types.Content:
    return types.Content(
        role="model",
        parts=[types.Part.from_function_call(name=name, args=args)],
    )


def _model_text(text: str) -> types.Content:
    return types.Content(
        role="model",
        parts=[types.Part.from_text(text=text)],
    )


def test_production_agent_hierarchy_and_app_exports():
    """Verify the `adk web` / `adk run` exported agent tree structure."""
    assert production_app.name == "flight_planner"
    assert production_app.root_agent is root_agent
    assert root_agent.name == "flight_dispatcher_agent"

    sub_names = [sa.name for sa in root_agent.sub_agents]
    assert sub_names == ["weather_briefing_agent", "simbrief_ops_agent"]

    weather_agent = root_agent.sub_agents[0]
    assert any(isinstance(t, McpToolset) for t in weather_agent.tools)


def test_adk_cli_agent_loader_discovers_flight_planner():
    """Verify `adk web .` and `adk run flight_planner` discover the App cleanly."""
    project_root = Path(__file__).resolve().parent.parent
    loader = AgentLoader(str(project_root))
    loaded = loader.load_agent("flight_planner")
    assert isinstance(loaded, App)
    assert loaded.name == "flight_planner"
    assert loaded.root_agent.name == "flight_dispatcher_agent"


async def test_weather_sub_agent_handles_optional_last_ofp_state_and_tool_call(request):
    """Verify weather_briefing_agent renders `{last_ofp?}` safely even before any OFP is loaded."""

    def stub_get_live_atis(icao_code: str) -> dict[str, Any]:
        """Return stubbed live ATIS for testing weather_briefing_agent delegation."""
        return {
            "icao": icao_code.upper(),
            "source": "faa_datis",
            "atis_code": "B",
            "text": "ORD ATIS INFO B 2051Z. 27015KT 10SM FEW050 A3014.",
        }

    fake_llm = ScriptedFakeLlm(
        responses=[
            _fn_call("transfer_to_agent", {"agent_name": "weather_briefing_agent"}),
            _fn_call("stub_get_live_atis", {"icao_code": "KORD"}),
            _model_text("KORD ATIS Information Bravo reports winds 270 at 15 kt, VFR, altimeter 30.14."),
        ]
    )

    agent = create_flight_dispatcher_agent(model=fake_llm, weather_tools=[stub_get_live_atis])
    app_name = f"test_{request.node.name}"
    runner = InMemoryRunner(app=App(name=app_name, root_agent=agent))
    try:
        session = await runner.session_service.create_session(
            app_name=app_name, user_id="pilot1"
        )
        msg = types.Content(
            role="user",
            parts=[types.Part.from_text(text="What is the live ATIS at KORD?")],
        )
        events = [
            e
            async for e in runner.run_async(
                user_id="pilot1", session_id=session.id, new_message=msg
            )
        ]
        authors = {e.author for e in events}
        assert "flight_dispatcher_agent" in authors
        assert "weather_briefing_agent" in authors
        texts = [
            p.text
            for e in events
            if e.content and e.content.parts
            for p in e.content.parts
            if p.text
        ]
        assert any("Information Bravo" in t for t in texts)
    finally:
        await runner.close()


async def test_coordinator_tool_call_and_callbacks_persist_state(request):
    fake_llm = ScriptedFakeLlm(
        responses=[
            _fn_call("set_simbrief_user_id", {"simbrief_id": "778899"}),
            _model_text("Saved your SimBrief Pilot ID 778899."),
        ]
    )
    agent = create_flight_dispatcher_agent(model=fake_llm, weather_tools=[])
    app_name = f"test_{request.node.name}"
    runner = InMemoryRunner(app=App(name=app_name, root_agent=agent))
    try:
        session = await runner.session_service.create_session(
            app_name=app_name, user_id="pilot1"
        )
        msg = types.Content(
            role="user",
            parts=[types.Part.from_text(text="My SimBrief Pilot ID is 778899")],
        )
        events = [
            e
            async for e in runner.run_async(
                user_id="pilot1", session_id=session.id, new_message=msg
            )
        ]

        final_texts = [
            p.text
            for e in events
            if e.content and e.content.parts
            for p in e.content.parts
            if p.text
        ]
        assert any("778899" in t for t in final_texts)

        updated = await runner.session_service.get_session(
            app_name=app_name, user_id="pilot1", session_id=session.id
        )
        assert updated is not None
        assert updated.state["user:simbrief_user_id"] == "778899"
    finally:
        await runner.close()


async def test_multi_agent_transfer_fetch_and_adk_artifact_download(
    request,
    sample_simbrief_payload,
    temp_store: FlightHistoryStore,
    tmp_path: Path,
):
    """Exercise coordinator -> simbrief_ops_agent transfer, fetch OFP, and ADK artifact save."""
    downloads_dir = tmp_path / "downloads"
    mock_client = SimBriefClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=sample_simbrief_payload)
        )
    )
    configure_tool_dependencies(
        simbrief_client=mock_client,
        history_store=temp_store,
        downloads_dir=downloads_dir,
    )

    fake_llm = ScriptedFakeLlm(
        responses=[
            # Turn 1: coordinator delegates to simbrief_ops_agent
            _fn_call("transfer_to_agent", {"agent_name": "simbrief_ops_agent"}),
            # simbrief_ops_agent fetches latest flight
            _fn_call("get_latest_flight", {"simbrief_id": "123456"}),
            # simbrief_ops_agent downloads kneeboard TXT artifact
            _fn_call("download_ofp_artifact", {"format": "txt"}),
            # Final natural-language response to user
            _model_text("Fetched UAL421 (KORD->KSFO) and saved your kneeboard .txt briefing."),
        ]
    )

    agent = create_flight_dispatcher_agent(model=fake_llm, weather_tools=[])
    app_name = f"test_{request.node.name}"
    runner = InMemoryRunner(app=App(name=app_name, root_agent=agent))
    try:
        session = await runner.session_service.create_session(
            app_name=app_name, user_id="pilot1"
        )
        msg = types.Content(
            role="user",
            parts=[
                types.Part.from_text(
                    text="Fetch my latest SimBrief flight (ID 123456) and download a txt kneeboard."
                )
            ],
        )
        events = [
            e
            async for e in runner.run_async(
                user_id="pilot1", session_id=session.id, new_message=msg
            )
        ]

        authors = {e.author for e in events}
        assert "flight_dispatcher_agent" in authors
        assert "simbrief_ops_agent" in authors

        # Verify session state shared across agents
        updated = await runner.session_service.get_session(
            app_name=app_name, user_id="pilot1", session_id=session.id
        )
        assert updated is not None
        assert updated.state["last_ofp"]["origin"] == "KORD"
        assert updated.state["last_ofp"]["destination"] == "KSFO"

        # Verify real ADK InMemoryArtifactService persisted the kneeboard file!
        artifact_keys = await runner.artifact_service.list_artifact_keys(
            app_name=app_name, user_id="pilot1", session_id=session.id
        )
        assert len(artifact_keys) == 1
        assert artifact_keys[0].endswith("_kneeboard.txt")

        loaded = await runner.artifact_service.load_artifact(
            app_name=app_name,
            user_id="pilot1",
            session_id=session.id,
            filename=artifact_keys[0],
        )
        assert loaded is not None
        assert loaded.inline_data is not None
        assert b"MSFS2024 PILOT KNEEBOARD BRIEFING" in loaded.inline_data.data
    finally:
        await runner.close()


async def test_multi_turn_hitl_create_flight_workflow(
    request,
    sample_simbrief_payload,
    temp_store: FlightHistoryStore,
    tmp_path: Path,
):
    """Exercise full HITL loop: plan -> pre-filled dispatch URL -> user confirms -> fetch by static_id."""
    mock_client = SimBriefClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=sample_simbrief_payload)
        )
    )
    configure_tool_dependencies(
        simbrief_client=mock_client,
        history_store=temp_store,
        downloads_dir=tmp_path / "downloads",
    )

    fake_llm = ScriptedFakeLlm(
        responses=[
            # Turn 1: coordinator computes assumptions then hands off to simbrief_ops_agent
            _fn_call(
                "plan_flight_assumptions",
                {
                    "origin": "KORD",
                    "destination": "KSFO",
                    "aircraft_type": "A20N",
                    "flight_rules": "IFR",
                    "alternate_required": True,
                },
            ),
            _fn_call("transfer_to_agent", {"agent_name": "simbrief_ops_agent"}),
            _fn_call(
                "build_dispatch_url",
                {
                    "origin": "KORD",
                    "destination": "KSFO",
                    "aircraft_type": "A20N",
                    "flight_rules": "IFR",
                    "alternate": "KOAK",
                    "reserve_rule": "45",
                    "contingency_pct": "5",
                    "static_id": "ADK_KORD_KSFO_20261222",
                },
            ),
            _model_text("Please open the pre-filled SimBrief link, click Generate, and tell me when ready."),
            # Turn 2: user confirms generation; simbrief_ops_agent pulls by pending static_id
            _fn_call("get_flight_by_static_id", {"simbrief_id": "123456"}),
            _model_text("Your new OFP for KORD -> KSFO has been fetched!"),
        ]
    )

    agent = create_flight_dispatcher_agent(model=fake_llm, weather_tools=[])
    app_name = f"test_{request.node.name}"
    runner = InMemoryRunner(app=App(name=app_name, root_agent=agent))
    try:
        session = await runner.session_service.create_session(
            app_name=app_name, user_id="pilot1"
        )

        # Turn 1: Create flight (HITL pause)
        turn1_msg = types.Content(
            role="user",
            parts=[types.Part.from_text(text="Plan an IFR flight from KORD to KSFO in an A20N.")],
        )
        _ = [
            e
            async for e in runner.run_async(
                user_id="pilot1", session_id=session.id, new_message=turn1_msg
            )
        ]

        mid_session = await runner.session_service.get_session(
            app_name=app_name, user_id="pilot1", session_id=session.id
        )
        assert mid_session is not None
        assert mid_session.state["pending_dispatch_static_id"] == "ADK_KORD_KSFO_20261222"
        assert "dispatch.simbrief.com/options/custom?" in mid_session.state["pending_dispatch_url"]

        # Turn 2: Human clicked Generate in SimBrief and notifies the agent
        turn2_msg = types.Content(
            role="user",
            parts=[types.Part.from_text(text="I clicked Generate in SimBrief! Please fetch it.")],
        )
        _ = [
            e
            async for e in runner.run_async(
                user_id="pilot1", session_id=session.id, new_message=turn2_msg
            )
        ]

        final_session = await runner.session_service.get_session(
            app_name=app_name, user_id="pilot1", session_id=session.id
        )
        assert final_session is not None
        assert final_session.state["pending_dispatch_static_id"] == ""
        assert final_session.state["last_ofp"]["ofp_id"] == "99887766"

        tracked = temp_store.get_by_static_id("ADK_KORD_KSFO_20261222")
        assert tracked is not None
        assert tracked.status == "fetched"
    finally:
        await runner.close()
