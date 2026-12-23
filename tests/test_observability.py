"""Comprehensive tests for structured JSON logging, custom OTel spans, and active PII redaction."""

from __future__ import annotations

import io
import json
import logging
from typing import Any

import httpx
import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import InMemoryRunner
from google.genai import types
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from flight_planner.agent import app as production_app
from flight_planner.agent import create_flight_planner_app
from flight_planner.observability import (
    ObservabilityPlugin,
    configure_structured_logging,
    configure_tracing,
    log_event,
    pseudonymize_identifier,
    redact_data,
    redact_text,
    start_custom_span,
)
from flight_planner.observability.tracing import reset_tracer_provider
from flight_planner.planning import compute_flight_assumptions
from flight_planner.services.simbrief_client import SimBriefClient
from flight_planner.services.weather_client import AviationWeatherClient


@pytest.fixture
def span_exporter():
    """Attach an isolated in-memory OpenTelemetry span exporter for each test."""
    exporter = InMemorySpanExporter()
    configure_tracing(enable_cloud_trace=False, exporter=exporter, force=True)
    yield exporter
    exporter.clear()
    reset_tracer_provider()


class InspectingFakeLlm(BaseLlm):
    """FakeLlm that records every LlmRequest it receives so tests can assert PII scrubbing."""

    model: str = "fake-gemini"

    def __init__(self, responses: list[types.Content]) -> None:
        super().__init__(model="fake-gemini")
        self._responses = list(responses)
        self._seen_requests: list[Any] = []

    async def generate_content_async(self, llm_request, stream: bool = False):
        self._seen_requests.append(llm_request)
        content = (
            self._responses.pop(0)
            if self._responses
            else types.Content(role="model", parts=[types.Part.from_text(text="done")])
        )
        yield LlmResponse(content=content)


class TestActivePiiRedaction:
    def test_redacts_common_pii_and_credentials(self):
        raw = (
            "Contact pilot@example.com or +1-555-234-5678, SSN 123-45-6789, "
            "card 4532-0151-1283-0366, key AIzaSyB1234567890abcdefghijk, "
            "auth Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig, ip 192.168.1.42, "
            "url https://www.simbrief.com/api/xml.fetcher.php?userid=987654&json=1"
        )
        res = redact_text(raw)
        assert res.redacted is True
        assert set(res.categories) >= {
            "email",
            "phone",
            "ssn",
            "credit_card",
            "api_key",
            "secret",
            "ip_address",
            "url_credential",
        }
        for secret in (
            "pilot@example.com",
            "555-234-5678",
            "123-45-6789",
            "4532-0151-1283-0366",
            "AIzaSyB1234567890abcdefghijk",
            "eyJhbGciOiJIUzI1NiJ9",
            "192.168.1.42",
            "987654",
        ):
            assert secret not in res.text

    def test_preserves_aviation_data_without_false_positives(self):
        aviation_text = (
            "KORD 222051Z 27015KT 10SM FEW050 05/M01 A3014 | "
            "ATIS 128.075 | FL360 | 36000 ft | "
            "https://dispatch.simbrief.com/options/custom?orig=KORD&dest=KSFO&altn=KOAK&resvrule=45"
        )
        res = redact_text(aviation_text)
        assert res.redacted is False
        assert res.text == aviation_text

    def test_redact_data_pseudonymizes_pilot_ids_and_scrubs_secrets(self):
        payload = {
            "simbrief_id": "123456",
            "api_key": "super-secret-value",
            "nested": {"email": "captain@airline.test", "origin": "KORD"},
        }
        scrubbed = redact_data(payload)
        assert scrubbed["simbrief_id"] == pseudonymize_identifier("123456")
        assert "123456" not in scrubbed["simbrief_id"]
        assert scrubbed["api_key"] == "[REDACTED]"
        assert scrubbed["nested"]["email"] == "[REDACTED]"
        assert scrubbed["nested"]["origin"] == "KORD"


class TestStructuredJsonLoggingAndTraceCorrelation:
    def test_emits_cloud_logging_json_with_trace_correlation_and_redaction(
        self, span_exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-flight-proj")
        stream = io.StringIO()
        test_logger = configure_structured_logging(
            level="INFO",
            stream=stream,
            logger_name="flight_planner.test_json",
            force=True,
        )

        with start_custom_span("flight_planner.test.op", attributes={"simbrief_id": "555123"}) as span:
            log_event(
                test_logger,
                logging.INFO,
                "test.audit",
                "Pilot email captain@example.com triggered lookup",
                span=span,
                simbrief_id="555123",
                origin="KORD",
            )

        lines = [ln for ln in stream.getvalue().splitlines() if ln.strip()]
        assert len(lines) == 1
        record = json.loads(lines[0])

        assert record["severity"] == "INFO"
        assert record["event"] == "test.audit"
        assert "captain@example.com" not in record["message"]
        assert "[REDACTED_EMAIL]" in record["message"]
        assert record["pii_redacted_in_message"] == ["email"]
        assert record["fields"]["origin"] == "KORD"
        assert "555123" not in record["fields"]["simbrief_id"]
        # Trace correlation fields for Google Cloud Logging <-> Cloud Trace
        assert len(record["trace_id"]) == 32
        assert len(record["span_id"]) == 16
        assert record["logging.googleapis.com/trace"] == (
            f"projects/demo-flight-proj/traces/{record['trace_id']}"
        )
        assert record["logging.googleapis.com/spanId"] == record["span_id"]


class TestCustomSpanInstrumentation:
    async def test_services_and_planning_emit_custom_otel_spans(
        self,
        span_exporter: InMemorySpanExporter,
        sample_simbrief_payload,
        sample_datis_payload,
    ):
        # 1. SimBrief client span
        sb_client = SimBriefClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json=sample_simbrief_payload)
            )
        )
        await sb_client.fetch_ofp("123456")

        # 2. Weather client ATIS span
        wx_client = AviationWeatherClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json=sample_datis_payload)
                if "datis.clowd.io" in str(req.url)
                else httpx.Response(204)
            )
        )
        await wx_client.get_best_atis("KORD")

        # 3. Planning span
        compute_flight_assumptions(origin="KORD", destination="KSFO", flight_rules="IFR")

        spans = {s.name: s for s in span_exporter.get_finished_spans()}
        assert "flight_planner.simbrief.fetch_ofp" in spans
        assert "flight_planner.weather.get_atis" in spans
        assert "flight_planner.planning.compute_assumptions" in spans

        sb_span = spans["flight_planner.simbrief.fetch_ofp"]
        assert sb_span.status.status_code == StatusCode.OK
        assert sb_span.attributes["ofp.origin"] == "KORD"
        assert "123456" not in str(sb_span.attributes["simbrief.pilot_ref"])
        assert sb_span.attributes["flight_planner.duration_ms"] >= 0

        atis_span = spans["flight_planner.weather.get_atis"]
        assert atis_span.attributes["atis.resolved_source"] == "faa_datis"

    def test_custom_span_records_error_status_on_exception(
        self, span_exporter: InMemorySpanExporter
    ):
        with pytest.raises(RuntimeError):
            with start_custom_span("flight_planner.test.fail"):
                raise RuntimeError("Failed for pilot@example.com")

        finished = span_exporter.get_finished_spans()
        assert len(finished) == 1
        assert finished[0].status.status_code == StatusCode.ERROR
        assert "pilot@example.com" not in (finished[0].status.description or "")
        assert "[REDACTED_EMAIL]" in (finished[0].status.description or "")


class TestAdkObservabilityPluginEndToEnd:
    def test_production_app_registers_observability_plugin(self):
        assert any(isinstance(p, ObservabilityPlugin) for p in production_app.plugins)

    async def test_plugin_redacts_pii_before_llm_and_emits_hierarchical_spans_and_json_logs(
        self, request, span_exporter: InMemorySpanExporter
    ):
        log_stream = io.StringIO()
        configure_structured_logging(
            level="INFO",
            stream=log_stream,
            logger_name="flight_planner",
            force=True,
        )

        fake_llm = InspectingFakeLlm(
            responses=[
                types.Content(
                    role="model",
                    parts=[
                        types.Part.from_function_call(
                            name="plan_flight_assumptions",
                            args={
                                "origin": "KORD",
                                "destination": "KSFO",
                                "aircraft_type": "A20N",
                                "flight_rules": "IFR",
                            },
                        )
                    ],
                ),
                types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="Planned IFR KORD to KSFO with 45-min reserve.")],
                ),
            ]
        )

        app_name = f"test_{request.node.name}"
        app = create_flight_planner_app(
            name=app_name,
            model=fake_llm,
            weather_tools=[],
            redact_llm_inputs=True,
        )
        runner = InMemoryRunner(app=app)
        try:
            session = await runner.session_service.create_session(
                app_name=app_name, user_id="pilot@example.com"
            )
            msg = types.Content(
                role="user",
                parts=[
                    types.Part.from_text(
                        text=(
                            "My email is captain@example.com, SSN 123-45-6789, "
                            "and key AIzaSyB1234567890abcdefghijk. "
                            "Plan an IFR flight from KORD to KSFO in an A20N."
                        )
                    )
                ],
            )
            _ = [
                e
                async for e in runner.run_async(
                    user_id="pilot@example.com", session_id=session.id, new_message=msg
                )
            ]

            # 1. Active PII redaction: LLM never saw raw email, SSN, or API key!
            assert fake_llm._seen_requests
            first_req_text = " ".join(
                p.text
                for c in (fake_llm._seen_requests[0].contents or [])
                for p in (c.parts or [])
                if p.text
            )
            assert "captain@example.com" not in first_req_text
            assert "123-45-6789" not in first_req_text
            assert "AIzaSyB1234567890abcdefghijk" not in first_req_text
            assert "[REDACTED_EMAIL]" in first_req_text
            assert "[REDACTED_SSN]" in first_req_text
            assert "[REDACTED_API_KEY]" in first_req_text
            # Aviation payload stayed intact
            assert "KORD" in first_req_text
            assert "KSFO" in first_req_text

            # 2. Custom hierarchical OpenTelemetry spans were emitted
            finished_spans = span_exporter.get_finished_spans()
            span_names = [s.name for s in finished_spans]
            assert "flight_planner.agent.flight_dispatcher_agent" in span_names
            assert "flight_planner.llm.call" in span_names
            assert "flight_planner.tool.plan_flight_assumptions" in span_names
            assert "flight_planner.planning.compute_assumptions" in span_names

            # Child spans share the agent span's trace_id
            agent_span = next(
                s for s in finished_spans if s.name == "flight_planner.agent.flight_dispatcher_agent"
            )
            tool_span = next(
                s for s in finished_spans if s.name == "flight_planner.tool.plan_flight_assumptions"
            )
            assert tool_span.context.trace_id == agent_span.context.trace_id
            assert tool_span.parent is not None
            assert tool_span.parent.span_id == agent_span.context.span_id

            # 3. Structured JSON logs captured every event with zero leaked raw PII
            raw_logs = log_stream.getvalue()
            assert "captain@example.com" not in raw_logs
            assert "123-45-6789" not in raw_logs
            assert "AIzaSyB1234567890abcdefghijk" not in raw_logs

            parsed_logs = [json.loads(line) for line in raw_logs.splitlines() if line.strip()]
            event_types = {entry["event"] for entry in parsed_logs}
            assert {
                "security.pii_redacted",
                "agent.start",
                "model.request",
                "tool.intent",
                "tool.outcome",
                "model.response",
                "agent.end",
            }.issubset(event_types)
        finally:
            await runner.close()
