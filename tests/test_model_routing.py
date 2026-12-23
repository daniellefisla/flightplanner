"""Tests for strategic Flash vs. Pro static tiering and dynamic ModelRoutingPlugin."""

from __future__ import annotations

from typing import Any

import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import InMemoryRunner
from google.genai import types
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from flight_planner.agent import app as production_app
from flight_planner.agent import create_flight_planner_app, root_agent
from flight_planner.config import DEFAULT_FLASH_MODEL, DEFAULT_PRO_MODEL, get_model_for_role
from flight_planner.model_routing import (
    ModelRoutingPlugin,
    ModelRoutingPolicy,
    evaluate_routing_decision,
)
from flight_planner.observability.tracing import configure_tracing, reset_tracer_provider
from flight_planner.storage import FlightHistoryStore


class ModelRecordingFakeLlm(BaseLlm):
    """FakeLlm that captures the final routed `llm_request.model` on every call."""

    model: str = "fake-gemini"

    def __init__(self, responses: list[types.Content]) -> None:
        super().__init__(model="fake-gemini")
        self._responses = list(responses)
        self._recorded_models: list[str | None] = []

    async def generate_content_async(self, llm_request, stream: bool = False):
        self._recorded_models.append(llm_request.model)
        content = (
            self._responses.pop(0)
            if self._responses
            else types.Content(role="model", parts=[types.Part.from_text(text="ok")])
        )
        yield LlmResponse(content=content)


class TestStaticTierAssignment:
    def test_production_agents_use_distinct_pro_and_flash_models(self):
        weather_agent = root_agent.sub_agents[0]
        simbrief_agent = root_agent.sub_agents[1]

        assert root_agent.model == DEFAULT_PRO_MODEL
        assert weather_agent.model == DEFAULT_FLASH_MODEL
        assert simbrief_agent.model == DEFAULT_FLASH_MODEL
        assert root_agent.model != weather_agent.model

        # ModelRoutingPlugin must be registered BEFORE ObservabilityPlugin on App
        plugin_types = [type(p).__name__ for p in production_app.plugins]
        assert "ModelRoutingPlugin" in plugin_types
        assert plugin_types.index("ModelRoutingPlugin") < plugin_types.index("ObservabilityPlugin")

    def test_role_model_env_overrides(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ADK_MODEL_PRO", "gemini-2.5-pro")
        monkeypatch.setenv("ADK_MODEL_FLASH", "gemini-2.5-flash")
        assert get_model_for_role("coordinator") == "gemini-2.5-pro"
        assert get_model_for_role("weather") == "gemini-2.5-flash"
        assert get_model_for_role("simbrief") == "gemini-2.5-flash"


class TestDynamicRoutingPolicy:
    def _policy(self, *, dynamic: bool = True) -> ModelRoutingPolicy:
        return ModelRoutingPolicy(
            pro_model="gemini-3.1-pro-preview",
            flash_model="gemini-3.5-flash",
            dynamic_routing_enabled=dynamic,
        )

    @pytest.mark.parametrize(
        "prompt",
        [
            "What is the METAR at KJFK?",
            "Download my PDF flight plan",
            "List my tracked flights",
            "My SimBrief Pilot ID is 123456",
            "I clicked generated",
        ],
    )
    def test_coordinator_downgrades_simple_lookups_to_flash(self, prompt: str):
        decision = evaluate_routing_decision(
            agent_name="flight_dispatcher_agent",
            user_text=prompt,
            message_count=1,
            policy=self._policy(),
        )
        assert decision.tier == "flash"
        assert decision.target_model == "gemini-3.5-flash"
        assert decision.downgraded is True

    def test_coordinator_uses_pro_for_complex_ifr_flight_planning(self):
        decision = evaluate_routing_decision(
            agent_name="flight_dispatcher_agent",
            user_text=(
                "Plan an IFR flight from KORD to KSFO in an A20N, evaluate FAA 1-2-3 "
                "alternates and fuel reserves, and cross-check live ATIS."
            ),
            message_count=2,
            policy=self._policy(),
        )
        assert decision.tier == "pro"
        assert decision.target_model == "gemini-3.1-pro-preview"
        assert decision.downgraded is False
        assert decision.complexity_score >= 4

    def test_weather_specialist_uses_flash_normally_and_escalates_on_hazards(self):
        routine = evaluate_routing_decision(
            agent_name="weather_briefing_agent",
            user_text="Get METAR for KORD",
            message_count=2,
            policy=self._policy(),
        )
        assert routine.tier == "flash"
        assert routine.escalated is False

        hazardous = evaluate_routing_decision(
            agent_name="weather_briefing_agent",
            user_text=(
                "Cross-check live ATIS for KORD and KSFO, check SIGMETs for icing, "
                "and assess whether VFR into IMC is a hazard."
            ),
            message_count=2,
            policy=self._policy(),
        )
        assert hazardous.tier == "pro"
        assert hazardous.target_model == "gemini-3.1-pro-preview"
        assert hazardous.escalated is True

    def test_simbrief_specialist_always_routes_to_flash(self):
        decision = evaluate_routing_decision(
            agent_name="simbrief_ops_agent",
            user_text="Build the dispatch URL for KORD to KSFO with alternate KOAK.",
            message_count=3,
            policy=self._policy(),
        )
        assert decision.tier == "flash"
        assert decision.target_model == "gemini-3.5-flash"

    def test_static_mode_disables_dynamic_downgrades_and_escalations(self):
        decision = evaluate_routing_decision(
            agent_name="flight_dispatcher_agent",
            user_text="Download my PDF",
            message_count=1,
            policy=self._policy(dynamic=False),
        )
        assert decision.tier == "pro"
        assert decision.reason == "static_coordinator_pro"


async def test_model_routing_plugin_dynamically_switches_models_in_runner(
    request, temp_store: FlightHistoryStore
):
    exporter = InMemorySpanExporter()
    configure_tracing(enable_cloud_trace=False, exporter=exporter, force=True)
    try:
        fake_llm = ModelRecordingFakeLlm(
            responses=[
                # Turn 1 (simple lookup on coordinator -> downgraded to Flash)
                types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="Checking METAR at KJFK.")],
                ),
                # Turn 2 (complex IFR planning on coordinator -> Pro -> transfers to simbrief_ops_agent -> Flash)
                types.Content(
                    role="model",
                    parts=[
                        types.Part.from_function_call(
                            name="transfer_to_agent",
                            args={"agent_name": "simbrief_ops_agent"},
                        )
                    ],
                ),
                types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="SimBrief ops ready on Flash.")],
                ),
            ]
        )

        app_name = f"test_{request.node.name}"
        policy = ModelRoutingPolicy(
            pro_model="gemini-3.1-pro-preview",
            flash_model="gemini-3.5-flash",
            dynamic_routing_enabled=True,
        )
        app = create_flight_planner_app(
            name=app_name,
            model=fake_llm,
            weather_tools=[],
            enable_context_cache=False,
            history_store=temp_store,
            routing_policy=policy,
        )
        runner = InMemoryRunner(app=app)
        try:
            session = await runner.session_service.create_session(
                app_name=app_name, user_id="pilot_router"
            )

            # Turn 1: simple single-intent lookup -> routed to Flash
            _ = [
                e
                async for e in runner.run_async(
                    user_id="pilot_router",
                    session_id=session.id,
                    new_message=types.Content(
                        role="user",
                        parts=[types.Part.from_text(text="What is the METAR at KJFK?")],
                    ),
                )
            ]

            # Turn 2: complex planning -> Coordinator on Pro, then specialist simbrief_ops_agent on Flash
            _ = [
                e
                async for e in runner.run_async(
                    user_id="pilot_router",
                    session_id=session.id,
                    new_message=types.Content(
                        role="user",
                        parts=[
                            types.Part.from_text(
                                text="Plan an IFR flight from KORD to KSFO with FAA 1-2-3 alternates and fuel reserves."
                            )
                        ],
                    ),
                )
            ]

            assert fake_llm._recorded_models == [
                "gemini-3.5-flash",        # Turn 1: coordinator downgraded simple lookup
                "gemini-3.1-pro-preview",  # Turn 2: coordinator complex reasoning
                "gemini-3.5-flash",        # Turn 2: simbrief_ops_agent specialist fast execution
            ]

            routing_spans = [
                s for s in exporter.get_finished_spans()
                if s.name == "flight_planner.routing.select_model"
            ]
            assert len(routing_spans) == 3
            assert [s.attributes["routing.tier"] for s in routing_spans] == [
                "flash",
                "pro",
                "flash",
            ]

            # Verify ObservabilityPlugin saw the routed models on flight_planner.llm.call spans
            llm_spans = [
                s for s in exporter.get_finished_spans()
                if s.name == "flight_planner.llm.call"
            ]
            assert [s.attributes["llm.model"] for s in llm_spans] == [
                "gemini-3.5-flash",
                "gemini-3.1-pro-preview",
                "gemini-3.5-flash",
            ]
        finally:
            await runner.close()
    finally:
        reset_tracer_provider()
