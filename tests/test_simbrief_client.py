"""Unit tests for SimBrief HTTP client, OFP JSON parser, and URL builders."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from flight_planner.models import FlightPlanRequest
from flight_planner.services.simbrief_client import (
    SimBriefClient,
    SimBriefError,
    build_simbrief_dispatch_url,
    build_simbrief_edit_url,
    parse_simbrief_ofp,
)


class TestSimBriefParserAndUrls:
    def test_parse_simbrief_ofp_full_payload(self, sample_simbrief_payload):
        ofp = parse_simbrief_ofp(sample_simbrief_payload)
        assert ofp.ofp_id == "99887766"
        assert ofp.static_id == "ADK_KORD_KSFO_20261222"
        assert ofp.origin.icao_code == "KORD"
        assert ofp.origin.planned_runway == "27L"
        assert ofp.destination.icao_code == "KSFO"
        assert ofp.alternates[0].icao_code == "KOAK"
        assert ofp.fuel.plan_ramp == 28272
        assert ofp.times.est_time_enroute_hm == "04:00"
        assert ofp.downloads.pdf_url == (
            "https://www.simbrief.com/ofp/flightplans/KORDKSFO_PDF_1798000000.pdf"
        )
        assert ofp.downloads.msfs_pln_url == (
            "https://www.simbrief.com/ofp/flightplans/KORDKSFO_MFS24_1798000000.pln"
        )
        assert ofp.downloads.msfs_format_name == "MSFS 2024"
        assert len(ofp.navlog) == 2

    def test_parse_simbrief_handles_empty_dict_alternate_and_vfr_atc(self, sample_simbrief_payload):
        payload = dict(sample_simbrief_payload)
        payload["alternate"] = {}
        payload["atc"] = {
            "callsign": "N172SP",
            "flightplan_text": "(FPL-N172SP-VG\n-C172/L-S/C\n-KSMO1800\n-N0105A055 DCT\n-KSBA0100)",
        }
        ofp = parse_simbrief_ofp(payload)
        assert ofp.alternates == []
        assert ofp.flight_rules == "V"

    def test_parse_simbrief_raises_on_api_error_status(self):
        with pytest.raises(SimBriefError, match="Unknown UserID"):
            parse_simbrief_ofp({"fetch": {"status": "Error: Unknown UserID"}})

    def test_build_simbrief_dispatch_url_parameters(self):
        req = FlightPlanRequest(
            origin="KORD",
            destination="KSFO",
            aircraft_type="B738",
            flight_rules="IFR",
            alternate="KOAK",
            reserve_rule="45",
            contingency_pct="5",
            added_fuel=1200,
            cruising_altitude="FL360",
            route="BAE J146 GLD",
            callsign="UAL421",
            static_id="ADK_TEST_1",
        )
        url, static_id = build_simbrief_dispatch_url(req)
        assert static_id == "ADK_TEST_1"
        parsed = urlparse(url)
        assert parsed.netloc == "dispatch.simbrief.com"
        assert parsed.path == "/options/custom"
        qs = parse_qs(parsed.query)
        assert qs["orig"] == ["KORD"]
        assert qs["dest"] == ["KSFO"]
        assert qs["type"] == ["B738"]
        assert qs["flightrules"] == ["i"]
        assert qs["altn"] == ["KOAK"]
        assert qs["resvrule"] == ["45"]
        assert qs["contpct"] == ["5"]
        assert qs["addedfuel"] == ["1200"]
        assert qs["alt"] == ["FL360"]
        assert qs["static_id"] == ["ADK_TEST_1"]

    def test_build_simbrief_edit_url(self):
        assert (
            build_simbrief_edit_url("ADK_123")
            == "https://www.simbrief.com/system/dispatch.php?editflight=last&static_id=ADK_123"
        )
        assert (
            build_simbrief_edit_url()
            == "https://www.simbrief.com/system/dispatch.php?editflight=last"
        )


class TestSimBriefHttpClient:
    async def test_fetch_ofp_uses_userid_for_numeric_and_username_for_text(
        self, sample_simbrief_payload
    ):
        captured_queries: list[dict[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured_queries.append(dict(request.url.params))
            return httpx.Response(200, json=sample_simbrief_payload)

        client = SimBriefClient(transport=httpx.MockTransport(handler))
        ofp1, _ = await client.fetch_ofp("123456", static_id="ADK_1")
        ofp2, _ = await client.fetch_ofp("pilot_jane")

        assert ofp1.origin.icao_code == "KORD"
        assert ofp2.destination.icao_code == "KSFO"
        assert captured_queries[0] == {"json": "1", "userid": "123456", "static_id": "ADK_1"}
        assert captured_queries[1] == {"json": "1", "username": "pilot_jane"}

    async def test_fetch_ofp_http_400_raises_simbrief_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                json={"fetch": {"status": "Error: No flight plan on file for the specified user"}},
            )

        client = SimBriefClient(transport=httpx.MockTransport(handler))
        with pytest.raises(SimBriefError, match="No flight plan on file"):
            await client.fetch_ofp("999999")

    async def test_download_binary(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"%PDF-1.7 mock pdf bytes")

        client = SimBriefClient(transport=httpx.MockTransport(handler))
        data = await client.download_binary("https://www.simbrief.com/ofp/flightplans/test.pdf")
        assert data.startswith(b"%PDF-1.7")
