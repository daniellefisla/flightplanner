"""Unit tests for Google ADK Python SimBrief tools, state, SQLite log, and artifacts."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from google.genai import types

from flight_planner.services.simbrief_client import SimBriefClient
from flight_planner.storage import FlightHistoryStore
from flight_planner.tools.simbrief_tools import (
    build_dispatch_url,
    build_edit_url,
    configure_tool_dependencies,
    download_ofp_artifact,
    get_flight_by_static_id,
    get_latest_flight,
    list_tracked_flights,
    plan_flight_assumptions,
    set_simbrief_user_id,
)


@dataclass
class DummyToolContext:
    """Minimal stand-in for ADK `ToolContext` for isolated tool unit testing."""

    state: dict[str, Any] = field(default_factory=dict)
    saved_artifacts: dict[str, list[types.Part]] = field(default_factory=dict)

    async def save_artifact(
        self,
        filename: str,
        artifact: types.Part,
        custom_metadata: dict[str, Any] | None = None,
    ) -> int:
        versions = self.saved_artifacts.setdefault(filename, [])
        versions.append(artifact)
        return len(versions) - 1


def _make_mock_simbrief_client(payload: dict[str, Any]) -> SimBriefClient:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith(".pdf"):
            return httpx.Response(200, content=b"%PDF-1.7 MOCK OFP PDF CONTENT")
        if url.endswith(".pln"):
            return httpx.Response(
                200,
                content=b'<?xml version="1.0" encoding="UTF-8"?><SimBase.Document></SimBase.Document>',
            )
        return httpx.Response(200, json=payload)

    return SimBriefClient(transport=httpx.MockTransport(handler))


class TestSimBriefAdkTools:
    async def test_set_id_and_get_latest_flight_populates_state_and_history(
        self, sample_simbrief_payload, temp_store: FlightHistoryStore, tmp_path: Path
    ):
        configure_tool_dependencies(
            simbrief_client=_make_mock_simbrief_client(sample_simbrief_payload),
            history_store=temp_store,
            downloads_dir=tmp_path / "downloads",
        )
        ctx = DummyToolContext()

        res_id = set_simbrief_user_id("123456", ctx)  # type: ignore[arg-type]
        assert res_id["status"] == "success"
        assert ctx.state["user:simbrief_user_id"] == "123456"

        res = await get_latest_flight(ctx)  # type: ignore[arg-type]
        assert res["status"] == "success"
        assert res["ofp"]["origin"] == "KORD"
        assert res["ofp"]["destination"] == "KSFO"
        assert ctx.state["last_ofp"]["static_id"] == "ADK_KORD_KSFO_20261222"

        history = list_tracked_flights(ctx)  # type: ignore[arg-type]
        assert history["count"] == 1
        assert history["flights"][0]["ofp_id"] == "99887766"

    async def test_hitl_create_dispatch_url_and_subsequent_fetch(
        self, sample_simbrief_payload, temp_store: FlightHistoryStore, tmp_path: Path
    ):
        configure_tool_dependencies(
            simbrief_client=_make_mock_simbrief_client(sample_simbrief_payload),
            history_store=temp_store,
            downloads_dir=tmp_path / "downloads",
        )
        ctx = DummyToolContext(state={"user:simbrief_user_id": "123456"})

        assumptions = plan_flight_assumptions(
            origin="KSMO", destination="KSBA", aircraft_type="C172", flight_rules="VFR"
        )
        assert assumptions["status"] == "success"
        assert assumptions["assumptions"]["recommended_route"] == "DCT"

        dispatch = build_dispatch_url(
            origin="KORD",
            destination="KSFO",
            tool_context=ctx,  # type: ignore[arg-type]
            aircraft_type="A20N",
            flight_rules="IFR",
            alternate="KOAK",
            reserve_rule="45",
            contingency_pct="5",
            static_id="ADK_KORD_KSFO_20261222",
        )
        assert dispatch["status"] == "awaiting_human_generation"
        assert "dispatch.simbrief.com/options/custom?" in dispatch["dispatch_url"]
        assert ctx.state["pending_dispatch_static_id"] == "ADK_KORD_KSFO_20261222"

        # Simulate user clicking Generate in SimBrief and asking agent to fetch it
        fetched = await get_flight_by_static_id(ctx)  # type: ignore[arg-type]
        assert fetched["status"] == "success"
        assert fetched["source"] == "simbrief_live"
        assert ctx.state["pending_dispatch_static_id"] == ""

    async def test_build_edit_url_direct_and_conversational_merge(
        self, sample_simbrief_payload, temp_store: FlightHistoryStore, tmp_path: Path
    ):
        configure_tool_dependencies(
            simbrief_client=_make_mock_simbrief_client(sample_simbrief_payload),
            history_store=temp_store,
            downloads_dir=tmp_path / "downloads",
        )
        ctx = DummyToolContext(state={"user:simbrief_user_id": "123456"})
        await get_latest_flight(ctx)  # type: ignore[arg-type]

        # Direct browser edit
        direct = await build_edit_url(ctx)  # type: ignore[arg-type]
        assert direct["status"] == "awaiting_human_edit"
        assert "editflight=last&static_id=ADK_KORD_KSFO_20261222" in direct["direct_edit_url"]

        # Conversational edit: change alternate to KSJC and add 2000 lbs extra fuel
        merged = await build_edit_url(
            ctx,  # type: ignore[arg-type]
            new_alternate="KSJC",
            added_fuel=2000,
            new_cruising_altitude="FL340",
        )
        assert merged["status"] == "awaiting_human_edit"
        assert "altn=KSJC" in merged["prefilled_edit_url"]
        assert "addedfuel=2000" in merged["prefilled_edit_url"]
        assert "alt=FL340" in merged["prefilled_edit_url"]
        assert merged["merged_parameters"]["origin"] == "KORD"
        assert merged["merged_parameters"]["destination"] == "KSFO"

    async def test_download_all_formats_saves_disk_and_adk_artifacts(
        self, sample_simbrief_payload, temp_store: FlightHistoryStore, tmp_path: Path
    ):
        downloads_dir = tmp_path / "downloads"
        configure_tool_dependencies(
            simbrief_client=_make_mock_simbrief_client(sample_simbrief_payload),
            history_store=temp_store,
            downloads_dir=downloads_dir,
        )
        ctx = DummyToolContext(state={"user:simbrief_user_id": "123456"})

        for fmt, expected_suffix, expected_mime in (
            ("pdf", "_OFP.pdf", "application/pdf"),
            ("msfs_pln", ".pln", "application/xml"),
            ("txt", "_kneeboard.txt", "text/plain"),
            ("txt_full", "_OFP_full.txt", "text/plain"),
        ):
            res = await download_ofp_artifact(fmt, ctx)  # type: ignore[arg-type]
            assert res["status"] == "success", res
            assert res["filename"].endswith(expected_suffix)
            assert res["mime_type"] == expected_mime
            assert res["adk_artifact_saved"] is True
            assert Path(res["saved_path"]).exists()
            assert Path(res["saved_path"]).stat().st_size == res["bytes_written"]
            assert res["filename"] in ctx.saved_artifacts

    async def test_get_flight_by_static_id_falls_back_to_local_cache(
        self, sample_simbrief_payload, temp_store: FlightHistoryStore, tmp_path: Path
    ):
        # First fetch succeeds and caches payload in SQLite
        configure_tool_dependencies(
            simbrief_client=_make_mock_simbrief_client(sample_simbrief_payload),
            history_store=temp_store,
            downloads_dir=tmp_path / "downloads",
        )
        ctx = DummyToolContext(state={"user:simbrief_user_id": "123456"})
        await get_latest_flight(ctx)  # type: ignore[arg-type]

        # Now simulate SimBrief no longer serving that archived static_id
        failing_client = SimBriefClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    400, json={"fetch": {"status": "Error: Static ID expired"}}
                )
            )
        )
        configure_tool_dependencies(
            simbrief_client=failing_client,
            history_store=temp_store,
            downloads_dir=tmp_path / "downloads",
        )
        cached = await get_flight_by_static_id(
            ctx, static_id="ADK_KORD_KSFO_20261222"  # type: ignore[arg-type]
        )
        assert cached["status"] == "success"
        assert cached["source"] == "local_cache"
        assert cached["ofp"]["origin"] == "KORD"

    async def test_build_edit_url_for_specific_historical_static_id(
        self, sample_simbrief_payload, temp_store: FlightHistoryStore, tmp_path: Path
    ):
        configure_tool_dependencies(
            simbrief_client=_make_mock_simbrief_client(sample_simbrief_payload),
            history_store=temp_store,
            downloads_dir=tmp_path / "downloads",
        )
        ctx = DummyToolContext(
            state={
                "user:simbrief_user_id": "123456",
                # Simulate a different flight currently loaded in last_ofp
                "last_ofp": {"static_id": "OTHER_FLIGHT", "origin": "KJFK", "destination": "KBOS"},
            }
        )
        edited = await build_edit_url(
            ctx,  # type: ignore[arg-type]
            static_id="ADK_KORD_KSFO_20261222",
            new_aircraft_type="B738",
        )
        assert edited["status"] == "awaiting_human_edit"
        assert edited["merged_parameters"]["origin"] == "KORD"
        assert edited["merged_parameters"]["destination"] == "KSFO"
        assert edited["merged_parameters"]["aircraft_type"] == "B738"

