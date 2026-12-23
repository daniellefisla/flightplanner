"""Unit tests for deterministic aviation planning rules and kneeboard formatting."""

from __future__ import annotations

import pytest

from flight_planner.models import CloudLayer, MetarReport, TafPeriod, TafReport
from flight_planner.planning import (
    classify_flight_category,
    compute_ceiling_ft,
    compute_flight_assumptions,
    evaluate_faa_123_rule,
    evaluate_vfr_feasibility,
    recommend_runway_from_wind,
    render_kneeboard_txt,
)
from flight_planner.services.simbrief_client import parse_simbrief_ofp


class TestWeatherClassificationAnd123Rule:
    @pytest.mark.parametrize(
        "ceiling,vis,expected",
        [
            (400, 5.0, "LIFR"),
            (2000, 0.5, "LIFR"),
            (800, 5.0, "IFR"),
            (5000, 2.0, "IFR"),
            (2500, 10.0, "MVFR"),
            (None, 4.0, "MVFR"),
            (4500, 10.0, "VFR"),
            (None, 10.0, "VFR"),
            (None, None, "UNKNOWN"),
        ],
    )
    def test_classify_flight_category(self, ceiling, vis, expected):
        assert classify_flight_category(ceiling, vis) == expected

    def test_compute_ceiling_ignores_few_and_sct(self):
        clouds = [
            CloudLayer(cover="FEW", base_ft_agl=1200),
            CloudLayer(cover="SCT", base_ft_agl=1800),
            CloudLayer(cover="BKN", base_ft_agl=3500),
            CloudLayer(cover="OVC", base_ft_agl=5000),
        ]
        assert compute_ceiling_ft(clouds) == 3500
        assert compute_ceiling_ft([CloudLayer(cover="FEW", base_ft_agl=2000)]) is None

    def test_faa_123_rule_clear_taf_no_alternate_required(self):
        taf = TafReport(
            icao="KSFO",
            raw_text="TAF KSFO ...",
            periods=[TafPeriod(ceiling_ft_agl=3500, visibility_sm=10.0)],
        )
        required, reason = evaluate_faa_123_rule(taf=taf)
        assert required is False
        assert "1-2-3" in reason

    def test_faa_123_rule_low_ceiling_requires_alternate(self):
        taf = TafReport(
            icao="KSFO",
            raw_text="TAF KSFO ...",
            periods=[TafPeriod(ceiling_ft_agl=1200, visibility_sm=6.0)],
        )
        required, reason = evaluate_faa_123_rule(taf=taf)
        assert required is True
        assert "1200" in reason

    def test_faa_123_rule_no_taf_triggers_conservative_alternate(self):
        metar = MetarReport(
            icao="KSMO",
            raw_text="KSMO ...",
            flight_category="VFR",
            ceiling_ft_agl=None,
            visibility_sm=10.0,
        )
        required, reason = evaluate_faa_123_rule(metar=metar, taf=None)
        assert required is True
        assert "No TAF" in reason

    def test_vfr_feasibility_flags_imc_blocker(self):
        orig = MetarReport(icao="KORD", raw_text="", flight_category="VFR", visibility_sm=10.0)
        dest = MetarReport(
            icao="KSFO",
            raw_text="",
            flight_category="IFR",
            ceiling_ft_agl=700,
            visibility_sm=2.0,
        )
        result = evaluate_vfr_feasibility(orig, dest)
        assert result["vfr_feasible"] is False
        assert result["status"] == "IMC_BLOCKER"
        assert len(result["issues"]) == 1


class TestRunwayAndAssumptions:
    def test_recommend_runway_aligns_into_headwind_with_360_wrap(self):
        rec = recommend_runway_from_wind(["18R", "36L", "09"], wind_dir_deg=10, wind_speed_kt=15)
        assert rec["recommended_runway"] == "36L"
        assert rec["headwind_kt"] > 14.0

    def test_recommend_runway_calm_winds(self):
        rec = recommend_runway_from_wind(["27L", "09R"], wind_dir_deg=180, wind_speed_kt=2)
        assert rec["recommended_runway"] == "27L"
        assert "calm" in rec["reason"].lower()

    def test_compute_flight_assumptions_ifr(self):
        assumptions = compute_flight_assumptions(
            origin="KORD",
            destination="KSFO",
            aircraft_type="A20N",
            flight_rules="IFR",
            alternate_required=True,
        )
        assert assumptions.simbrief_flightrules_code == "i"
        assert assumptions.reserve_rule == "45"
        assert assumptions.contingency_pct == "5"
        assert assumptions.suggested_alternate == "KOAK"
        assert assumptions.recommended_route == "AUTO"

    def test_compute_flight_assumptions_vfr_ga(self):
        assumptions = compute_flight_assumptions(
            origin="KSMO",
            destination="KSBA",
            aircraft_type="C172",
            flight_rules="VFR",
            night_vfr=False,
        )
        assert assumptions.simbrief_flightrules_code == "v"
        assert assumptions.alternate_required is False
        assert assumptions.reserve_rule == "30"
        assert assumptions.recommended_route == "DCT"
        assert assumptions.recommended_altitude == "5500"

    def test_compute_flight_assumptions_night_vfr_uses_45_min_reserve(self):
        assumptions = compute_flight_assumptions(
            origin="KSMO",
            destination="KSBA",
            aircraft_type="C172",
            flight_rules="VFR",
            night_vfr=True,
        )
        assert assumptions.reserve_rule == "45"

    def test_render_kneeboard_txt_contains_key_sections(self, sample_simbrief_payload):
        ofp = parse_simbrief_ofp(sample_simbrief_payload)
        txt = render_kneeboard_txt(ofp)
        assert "FLIGHT SIMULATION USE ONLY (MSFS2024)" in txt
        assert "KORD (RWY 27L) --> KSFO (RWY 28R)" in txt
        assert "BLOCK / RAMP   : 28272 LBS" in txt
        assert "BAE" in txt
        assert "GLD" in txt
        assert "KOAK" in txt
