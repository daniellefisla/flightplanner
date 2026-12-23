"""Unit tests for AviationWeatherClient (NOAA AWC, FAA D-ATIS, VATSIM ATIS fallback)."""

from __future__ import annotations

import httpx

from flight_planner.services.weather_client import AviationWeatherClient


class TestAviationWeatherClient:
    async def test_metar_decoding_and_custom_user_agent(self, sample_awc_metar_vfr):
        seen_headers: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen_headers.update(dict(request.headers))
            return httpx.Response(200, json=sample_awc_metar_vfr)

        client = AviationWeatherClient(transport=httpx.MockTransport(handler))
        reports = await client.get_metar(["kord"])

        assert len(reports) == 1
        assert reports[0].icao == "KORD"
        assert reports[0].flight_category == "VFR"
        assert reports[0].altimeter_inhg == 30.14
        assert reports[0].wind_dir_deg == 270
        assert reports[0].wind_speed_kt == 15
        assert "MSFS2024-ADK-FlightPlanner" in seen_headers.get("user-agent", "")

    async def test_handles_http_204_no_content_cleanly(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(204)

        client = AviationWeatherClient(transport=httpx.MockTransport(handler))
        assert await client.get_metar(["KXYZ"]) == []
        assert await client.get_taf(["KXYZ"]) == []

    async def test_atis_three_tier_fallback_chain(
        self,
        sample_datis_payload,
        sample_vatsim_atis_payload,
        sample_awc_metar_vfr,
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "datis.clowd.io/api/KORD" in url:
                return httpx.Response(200, json=sample_datis_payload)
            if "datis.clowd.io/api/" in url:
                return httpx.Response(404, json={"error": "No D-ATIS"})
            if "afv-atis-data.json" in url:
                return httpx.Response(200, json=sample_vatsim_atis_payload)
            if "aviationweather.gov/api/data/metar" in url:
                metar = dict(sample_awc_metar_vfr[0], icaoId="KSMO", rawOb="KSMO 222051Z 24008KT 10SM CLR 20/10 A3000")
                return httpx.Response(200, json=[metar])
            return httpx.Response(404)

        client = AviationWeatherClient(transport=httpx.MockTransport(handler))

        # Tier 1: FAA D-ATIS (major US airport)
        kord_atis = await client.get_best_atis("KORD")
        assert len(kord_atis) == 1
        assert kord_atis[0].source == "faa_datis"
        assert kord_atis[0].atis_code == "B"

        # Tier 2: VATSIM ATIS fallback (international airport EGLL)
        egll_atis = await client.get_best_atis("EGLL")
        assert len(egll_atis) == 1
        assert egll_atis[0].source == "vatsim_atis"
        assert egll_atis[0].atis_code == "K"
        assert "HEATHROW INFORMATION KILO" in egll_atis[0].text

        # Tier 3: NOAA METAR fallback (smaller GA airport KSMO with no D-ATIS or VATSIM)
        ksmo_atis = await client.get_best_atis("KSMO")
        assert len(ksmo_atis) == 1
        assert ksmo_atis[0].source == "metar_fallback"
        assert "KSMO 222051Z" in ksmo_atis[0].text

    async def test_cross_check_simbrief_weather_detects_wind_and_altimeter_changes(
        self, sample_awc_metar_vfr, sample_datis_payload
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "aviationweather.gov/api/data/metar" in url:
                return httpx.Response(200, json=sample_awc_metar_vfr)
            if "datis.clowd.io/api/KORD" in url:
                return httpx.Response(200, json=sample_datis_payload)
            return httpx.Response(204)

        client = AviationWeatherClient(transport=httpx.MockTransport(handler))
        result = await client.cross_check_simbrief_weather(
            "KORD",
            simbrief_metar="KORD 221851Z 25010KT 10SM FEW045 04/M02 A3010",
        )
        assert result["matches_live"] is False
        assert any("Altimeter changed" in d for d in result["discrepancies"])
        assert any("Surface winds changed" in d for d in result["discrepancies"])

    async def test_evaluate_flight_weather_full_briefing(
        self,
        sample_awc_metar_vfr,
        sample_awc_metar_ifr,
        sample_awc_taf_triggers_123,
        sample_datis_payload,
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "aviationweather.gov/api/data/metar" in url:
                return httpx.Response(200, json=sample_awc_metar_vfr + sample_awc_metar_ifr)
            if "aviationweather.gov/api/data/taf" in url:
                return httpx.Response(200, json=sample_awc_taf_triggers_123)
            if "aviationweather.gov/api/data/airport" in url:
                if "KORD" in url:
                    return httpx.Response(
                        200, json=[{"icaoId": "KORD", "name": "O'Hare", "runways": [{"id": "09R/27L"}]}]
                    )
                return httpx.Response(
                    200, json=[{"icaoId": "KSFO", "name": "SFO", "runways": [{"id": "10L/28R"}]}]
                )
            if "datis.clowd.io/api/KORD" in url:
                return httpx.Response(200, json=sample_datis_payload)
            return httpx.Response(204)

        client = AviationWeatherClient(transport=httpx.MockTransport(handler))
        briefing = await client.evaluate_flight_weather(
            origin_icao="KORD",
            destination_icao="KSFO",
            flight_rules="VFR",
        )
        assert briefing["vfr_evaluation"]["vfr_feasible"] is False
        assert briefing["vfr_evaluation"]["status"] == "IMC_BLOCKER"
        assert briefing["ifr_alternate_evaluation"]["alternate_required"] is True
        assert briefing["origin"]["runway_recommendation"]["recommended_runway"] == "27L"
        assert briefing["destination"]["runway_recommendation"]["recommended_runway"] == "28R"
