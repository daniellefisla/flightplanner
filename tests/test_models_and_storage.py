"""Unit tests for Pydantic domain models and the SQLite FlightHistoryStore."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from flight_planner.models import (
    AirportNode,
    AlternateInfo,
    FlightPlanRequest,
    SimBriefOFP,
    normalize_icao,
)
from flight_planner.storage import FlightHistoryStore


class TestModels:
    def test_normalize_icao_valid(self):
        assert normalize_icao(" kjfk ") == "KJFK"
        assert normalize_icao("egll") == "EGLL"
        assert normalize_icao("sfo") == "SFO"

    @pytest.mark.parametrize("bad_code", ["", "A", "AB", "KJFKK", "KJ-K"])
    def test_normalize_icao_invalid(self, bad_code: str):
        with pytest.raises(ValueError):
            normalize_icao(bad_code)

    def test_flight_plan_request_validation_and_normalization(self):
        req = FlightPlanRequest(
            origin="kord",
            destination="ksfo",
            aircraft_type="a20n",
            flight_rules="IFR",
            alternate="koak, ksjc",
            added_fuel=1500,
        )
        assert req.origin == "KORD"
        assert req.destination == "KSFO"
        assert req.aircraft_type == "A20N"
        assert req.alternate == "KOAK,KSJC"
        assert req.added_fuel == 1500

    def test_flight_plan_request_rejects_negative_added_fuel(self):
        with pytest.raises(ValidationError):
            FlightPlanRequest(origin="KORD", destination="KSFO", added_fuel=-100)


class TestFlightHistoryStore:
    def test_record_draft_and_upgrade_to_fetched(self, temp_store: FlightHistoryStore):
        draft = temp_store.record_draft(
            simbrief_user_id="123456",
            static_id="ADK_KORD_KSFO_01",
            origin="KORD",
            destination="KSFO",
            alternate="KOAK",
            aircraft_icao="A20N",
            flight_rules="I",
            route="AUTO",
            initial_altitude="FL360",
            dispatch_url="https://dispatch.simbrief.com/options/custom?orig=KORD&dest=KSFO",
        )
        assert draft.status == "draft_url_created"
        assert draft.id is not None

        fetched_ofp = SimBriefOFP(
            ofp_id="998877",
            static_id="ADK_KORD_KSFO_01",
            simbrief_user_id="123456",
            aircraft_icao="A20N",
            flight_rules="I",
            route="BAE J146 GLD",
            initial_altitude_ft=36000,
            origin=AirportNode(icao_code="KORD"),
            destination=AirportNode(icao_code="KSFO"),
            alternates=[AlternateInfo(icao_code="KOAK")],
        )
        updated = temp_store.record_fetched_ofp(fetched_ofp, raw_payload={"mock": True})
        assert updated.id == draft.id
        assert updated.status == "fetched"
        assert updated.ofp_id == "998877"
        assert updated.dispatch_url == draft.dispatch_url

        rows = temp_store.list_flights(simbrief_user_id="123456")
        assert len(rows) == 1
        assert rows[0].static_id == "ADK_KORD_KSFO_01"
        assert temp_store.get_cached_ofp_payload("ADK_KORD_KSFO_01") == {"mock": True}

    def test_list_flights_filters_by_user(self, temp_store: FlightHistoryStore):
        temp_store.record_draft(
            simbrief_user_id="111",
            static_id="S1",
            origin="KJFK",
            destination="KBOS",
        )
        temp_store.record_draft(
            simbrief_user_id="222",
            static_id="S2",
            origin="EGLL",
            destination="LFPG",
        )
        assert len(temp_store.list_flights(simbrief_user_id="111")) == 1
        assert len(temp_store.list_flights(simbrief_user_id="222")) == 1
        assert len(temp_store.list_flights()) == 2
        assert temp_store.get_by_static_id("S2") is not None
        assert temp_store.get_by_static_id("MISSING") is None
