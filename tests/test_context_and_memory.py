"""Tests for conversational compaction, context caching, memory bank recall, and async memory consolidation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from google.adk.apps.app import ContextCacheConfig, EventsCompactionConfig
from google.adk.events import Event
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import InMemoryRunner
from google.genai import types
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from flight_planner.agent import app as production_app
from flight_planner.agent import create_flight_planner_app, root_agent
from flight_planner.memory import (
    FlightBriefingEventSummarizer,
    MemoryConsolidationPlugin,
    build_compaction_config,
    build_context_cache_config,
)
from flight_planner.observability.tracing import configure_tracing, reset_tracer_provider
from flight_planner.services.simbrief_client import SimBriefClient
from flight_planner.storage import FlightHistoryStore
from flight_planner.tools.simbrief_tools import configure_tool_dependencies


class ScriptedMemoryFakeLlm(BaseLlm):
    """Minimal scripted FakeLlm for testing compaction and memory consolidation."""

    model: str = "fake-gemini"

    def __init__(self, responses: list[types.Content]) -> None:
        super().__init__(model="fake-gemini")
        self._responses = list(responses)

    async def generate_content_async(self, llm_request, stream: bool = False):
        content = (
            self._responses.pop(0)
            if self._responses
            else types.Content(role="model", parts=[types.Part.from_text(text="acknowledged")])
        )
        yield LlmResponse(content=content)


def test_production_app_wires_compaction_context_cache_and_memory_tools():
    assert isinstance(production_app.events_compaction_config, EventsCompactionConfig)
    assert production_app.events_compaction_config.compaction_interval == 5
    assert production_app.events_compaction_config.overlap_size == 1
    assert isinstance(
        production_app.events_compaction_config.summarizer,
        FlightBriefingEventSummarizer,
    )

    assert isinstance(production_app.context_cache_config, ContextCacheConfig)
    assert production_app.context_cache_config.min_tokens == 2048
    assert production_app.context_cache_config.ttl_seconds == 1800

    assert any(isinstance(p, MemoryConsolidationPlugin) for p in production_app.plugins)

    tool_names = {
        getattr(t, "name", getattr(t, "__name__", "")) for t in root_agent.tools
    }
    assert {"preload_memory", "load_memory", "get_pilot_memory_profile"}.issubset(tool_names)


def test_context_cache_config_can_be_toggled():
    assert build_context_cache_config(enabled=False) is None
    cfg = build_context_cache_config(enabled=True, min_tokens=4096, ttl_seconds=900)
    assert cfg is not None
    assert cfg.min_tokens == 4096
    assert cfg.ttl_seconds == 900


async def test_flight_briefing_summarizer_preserves_aviation_facts_and_scrubs_pii():
    events = [
        Event(
            author="user",
            invocation_id="inv-1",
            timestamp=100.0,
            content=types.Content(
                role="user",
                parts=[
                    types.Part.from_text(
                        text="Email me at captain@example.com — plan IFR KORD to KSFO in A20N."
                    )
                ],
            ),
        ),
        Event(
            author="flight_dispatcher_agent",
            invocation_id="inv-1",
            timestamp=101.0,
            content=types.Content(
                role="model",
                parts=[
                    types.Part.from_function_call(
                        name="build_dispatch_url",
                        args={"origin": "KORD", "destination": "KSFO", "static_id": "ADK_KORD_KSFO_01"},
                    )
                ],
            ),
        ),
        Event(
            author="flight_dispatcher_agent",
            invocation_id="inv-1",
            timestamp=102.0,
            content=types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text="Created dispatch URL for ADK_KORD_KSFO_01 with KOAK alternate."
                    )
                ],
            ),
        ),
    ]

    # 1. Deterministic mode
    det_summarizer = FlightBriefingEventSummarizer()
    compacted = await det_summarizer.maybe_summarize_events(events=events)
    assert compacted is not None
    assert compacted.actions.compaction is not None
    assert compacted.actions.compaction.start_timestamp == 100.0
    assert compacted.actions.compaction.end_timestamp == 102.0
    summary_text = compacted.actions.compaction.compacted_content.parts[0].text
    assert "KORD" in summary_text
    assert "KSFO" in summary_text
    assert "KOAK" in summary_text
    assert "ADK_KORD_KSFO_01" in summary_text
    assert "build_dispatch_url" in summary_text
    assert "captain@example.com" not in summary_text
    assert "[REDACTED_EMAIL]" in summary_text

    # 2. LLM mode scrubs PII from LLM output too
    llm_summarizer = FlightBriefingEventSummarizer(
        llm=ScriptedMemoryFakeLlm(
            responses=[
                types.Content(
                    role="model",
                    parts=[
                        types.Part.from_text(
                            text="Summary: IFR KORD->KSFO for captain@example.com (static_id ADK_KORD_KSFO_01)."
                        )
                    ],
                )
            ]
        )
    )
    llm_compacted = await llm_summarizer.maybe_summarize_events(events=events)
    assert llm_compacted is not None
    llm_text = llm_compacted.actions.compaction.compacted_content.parts[0].text
    assert "captain@example.com" not in llm_text
    assert "[REDACTED_EMAIL]" in llm_text
    assert "KORD->KSFO" in llm_text


async def test_adk_sliding_window_compaction_triggers_automatically_in_runner(
    request, temp_store: FlightHistoryStore
):
    exporter = InMemorySpanExporter()
    configure_tracing(enable_cloud_trace=False, exporter=exporter, force=True)
    try:
        fake_llm = ScriptedMemoryFakeLlm(
            responses=[
                types.Content(role="model", parts=[types.Part.from_text(text="Turn 1 KORD noted.")]),
                types.Content(role="model", parts=[types.Part.from_text(text="Turn 2 KSFO noted.")]),
            ]
        )
        app_name = f"test_{request.node.name}"
        app = create_flight_planner_app(
            name=app_name,
            model=fake_llm,
            weather_tools=[],
            compaction_interval=2,
            overlap_size=1,
            enable_context_cache=False,
            history_store=temp_store,
        )
        runner = InMemoryRunner(app=app)
        try:
            session = await runner.session_service.create_session(
                app_name=app_name, user_id="pilot_compact"
            )
            for turn_text in ("Departing KORD", "Arriving KSFO in A20N"):
                msg = types.Content(role="user", parts=[types.Part.from_text(text=turn_text)])
                _ = [
                    e
                    async for e in runner.run_async(
                        user_id="pilot_compact", session_id=session.id, new_message=msg
                    )
                ]

            updated = await runner.session_service.get_session(
                app_name=app_name, user_id="pilot_compact", session_id=session.id
            )
            assert updated is not None
            compaction_events = [
                e for e in updated.events if e.actions and e.actions.compaction is not None
            ]
            assert len(compaction_events) >= 1
            compacted_text = (
                compaction_events[-1].actions.compaction.compacted_content.parts[0].text
            )
            assert "KORD" in compacted_text
            assert "KSFO" in compacted_text

            span_names = {s.name for s in exporter.get_finished_spans()}
            assert "flight_planner.memory.compact_events" in span_names
        finally:
            await runner.close()
    finally:
        reset_tracer_provider()


async def test_background_memory_consolidation_populates_adk_memory_and_sqlite_profile(
    request,
    sample_simbrief_payload,
    temp_store: FlightHistoryStore,
    tmp_path: Path,
):
    exporter = InMemorySpanExporter()
    configure_tracing(enable_cloud_trace=False, exporter=exporter, force=True)
    try:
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

        fake_llm = ScriptedMemoryFakeLlm(
            responses=[
                # Session 1: transfer to simbrief_ops_agent and fetch KORD -> KSFO A20N OFP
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
                    parts=[
                        types.Part.from_function_call(
                            name="get_latest_flight",
                            args={"simbrief_id": "123456"},
                        )
                    ],
                ),
                types.Content(
                    role="model",
                    parts=[
                        types.Part.from_text(
                            text="Fetched your KORD to KSFO IFR flight in an A20N (UAL421)."
                        )
                    ],
                ),
                # Session 2: recall structured profile via get_pilot_memory_profile
                types.Content(
                    role="model",
                    parts=[
                        types.Part.from_function_call(
                            name="get_pilot_memory_profile",
                            args={"category": "aircraft"},
                        )
                    ],
                ),
                types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="Your preferred aircraft is A20N.")],
                ),
            ]
        )

        app_name = f"test_{request.node.name}"
        app = create_flight_planner_app(
            name=app_name,
            model=fake_llm,
            weather_tools=[],
            enable_context_cache=False,
            history_store=temp_store,
        )
        consolidation_plugin = next(
            p for p in app.plugins if isinstance(p, MemoryConsolidationPlugin)
        )
        runner = InMemoryRunner(app=app)
        try:
            # --- Session 1 ---
            s1 = await runner.session_service.create_session(
                app_name=app_name, user_id="pilot_mem"
            )
            _ = [
                e
                async for e in runner.run_async(
                    user_id="pilot_mem",
                    session_id=s1.id,
                    new_message=types.Content(
                        role="user",
                        parts=[types.Part.from_text(text="Load my latest KORD to KSFO flight.")],
                    ),
                )
            ]

            # Wait for the non-blocking background consolidation task to finish
            await consolidation_plugin.drain(timeout=5.0)
            assert consolidation_plugin.consolidation_runs >= 1

            # Verify ADK MemoryService indexed the session for cross-session semantic recall
            search_res = await runner.memory_service.search_memory(
                app_name=app_name, user_id="pilot_mem", query="KORD KSFO A20N"
            )
            assert len(search_res.memories) >= 1

            # Verify SQLite pilot_memory_profiles captured consolidated structured preferences
            prefs = temp_store.list_pilot_memories(user_id="pilot_mem")
            pref_map = {(p["category"], p["memory_key"]): p["memory_value"] for p in prefs}
            assert pref_map[("aircraft", "preferred_aircraft")] == "A20N"
            assert pref_map[("airport", "frequent_origin_kord")] == "KORD"
            assert pref_map[("airport", "frequent_destination_ksfo")] == "KSFO"
            assert pref_map[("flight_rules", "preferred_flight_rules")] == "IFR"

            # Verify background consolidation emitted its custom OTel span
            span_names = {s.name for s in exporter.get_finished_spans()}
            assert "flight_planner.memory.consolidate_background" in span_names

            # --- Session 2 (brand new session recalling Session 1 consolidated memory!) ---
            s2 = await runner.session_service.create_session(
                app_name=app_name, user_id="pilot_mem"
            )
            s2_events = [
                e
                async for e in runner.run_async(
                    user_id="pilot_mem",
                    session_id=s2.id,
                    new_message=types.Content(
                        role="user",
                        parts=[types.Part.from_text(text="What aircraft do I usually fly?")],
                    ),
                )
            ]
            texts = [
                p.text
                for e in s2_events
                if e.content and e.content.parts
                for p in e.content.parts
                if p.text
            ]
            assert any("A20N" in t for t in texts)
        finally:
            # runner.close() must cleanly invoke MemoryConsolidationPlugin.close()
            await runner.close()
    finally:
        reset_tracer_provider()
