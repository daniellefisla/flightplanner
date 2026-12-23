"""Shared pytest fixtures for SimBrief OFPs, NOAA weather, ATIS, and isolated storage."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from flight_planner.storage import FlightHistoryStore
from flight_planner.tools.simbrief_tools import configure_tool_dependencies


@pytest.fixture(autouse=True)
def reset_tool_dependencies():
    """Ensure tool dependency overrides never leak between tests."""
    yield
    configure_tool_dependencies(
        simbrief_client=None,
        history_store=None,
        downloads_dir=None,
    )


@pytest.fixture
def temp_store(tmp_path: Path) -> FlightHistoryStore:
    """Isolated temporary SQLite flight history store."""
    return FlightHistoryStore(tmp_path / "test_flight_history.db")


@pytest.fixture
def sample_simbrief_payload() -> dict[str, Any]:
    """Realistic SimBrief `xml.fetcher.php?json=1` response including empty-dict quirks."""
    return {
        "fetch": {"userid": "123456", "static_id": "ADK_KORD_KSFO_20261222", "status": "Success"},
        "params": {
            "request_id": "99887766",
            "user_id": "123456",
            "static_id": "ADK_KORD_KSFO_20261222",
            "time_generated": "1798000000",
            "airac": "2613",
            "units": "lbs",
        },
        "general": {
            "icao_airline": "UAL",
            "flight_number": "421",
            "initial_altitude": "36000",
            "route": "O'HARE7 BAE J146 GLD J80 DVC MOD9",
            "route_distance": "1625",
            "avg_wind_comp": "-38",
            "costindex": "35",
        },
        "origin": {
            "icao_code": "KORD",
            "iata_code": "ORD",
            "name": "CHICAGO O'HARE INTL",
            "elevation": "680",
            "plan_rwy": "27L",
            "trans_alt": "18000",
            "metar": "KORD 221851Z 26012KT 10SM FEW045 04/M02 A3010",
            "taf": "TAF KORD 221720Z 2218/2324 26012KT P6SM SCT045",
        },
        "destination": {
            "icao_code": "KSFO",
            "iata_code": "SFO",
            "name": "SAN FRANCISCO INTL",
            "elevation": "13",
            "plan_rwy": "28R",
            "trans_alt": "18000",
            "metar": "KSFO 221856Z 29014KT 10SM SCT018 14/09 A3005",
            "taf": "TAF KSFO 221720Z 2218/2324 29015KT P6SM BKN015",
        },
        "alternate": {
            "icao_code": "KOAK",
            "name": "METRO OAKLAND INTL",
            "distance": "12",
            "burn": "2400",
            "plan_rwy": "30",
            "metar": "KOAK 221853Z 29012KT 10SM SCT020 14/09 A3005",
        },
        "aircraft": {
            "icaocode": "A20N",
            "name": "Airbus A320neo",
        },
        "fuel": {
            "enroute_burn": "18450",
            "contingency": "922",
            "alternate_burn": "2400",
            "reserve": "5100",
            "min_takeoff": "26872",
            "extra": "1000",
            "plan_takeoff": "27872",
            "taxi": "400",
            "plan_ramp": "28272",
            "avg_fuel_flow": "5200",
        },
        "weights": {
            "oew": "97665",
            "payload": "36200",
            "est_zfw": "133865",
            "est_tow": "161737",
            "est_ldw": "143287",
            "pax_count": "156",
            "cargo": "4200",
        },
        "times": {
            "est_time_enroute": "14400",
            "est_block": "15600",
            "sched_out": "1798003600",
            "sched_in": "1798019200",
        },
        "weather": {
            "orig_metar": "KORD 221851Z 26012KT 10SM FEW045 04/M02 A3010",
            "dest_metar": "KSFO 221856Z 29014KT 10SM SCT018 14/09 A3005",
        },
        "atc": {
            "callsign": "UAL421",
            "flightplan_text": "(FPL-UAL421-IS\n-A20N/M-SDE2E3FGHIJ1RWXY/LB1\n-KORD1900\n-N0450F360 DCT\n-KSFO0400 KOAK)",
        },
        "files": {
            "directory": "https://www.simbrief.com/ofp/flightplans/",
            "pdf": {"name": "PDF Document", "link": "KORDKSFO_PDF_1798000000.pdf"},
            "plan_html": {"name": "HTML Plan", "link": "KORDKSFO_HTML_1798000000.html"},
        },
        "fms_downloads": {
            "directory": "https://www.simbrief.com/ofp/flightplans/",
            "mfs24": {"name": "MSFS 2024", "link": "KORDKSFO_MFS24_1798000000.pln"},
            "mfs": {"name": "MSFS 2020", "link": "KORDKSFO_MFS_1798000000.pln"},
            "pmr": {"name": "PMDG Flightplan", "link": "KORDKSFO_PMR_1798000000.rte"},
        },
        "navlog": {
            "fix": [
                {
                    "ident": "BAE",
                    "name": "BADGER",
                    "via_airway": "DCT",
                    "altitude_feet": "24000",
                    "wind_dir": "275",
                    "wind_spd": "45",
                    "oat": "-32",
                    "distance": "68.5",
                    "time_leg": "600",
                    "fuel_plan_onboard": "25200",
                },
                {
                    "ident": "GLD",
                    "name": "GOODLAND",
                    "via_airway": "J146",
                    "altitude_feet": "36000",
                    "wind_dir": "270",
                    "wind_spd": "65",
                    "oat": "-54",
                    "distance": "620.0",
                    "time_leg": "5400",
                    "fuel_plan_onboard": "17500",
                },
            ]
        },
        "text": {
            "plan_html": "<div><h2>SIMBRIEF OFP</h2><p>UAL421 KORD to KSFO<br/>BLOCK FUEL 28272 LBS</p></div>",
        },
        # Classic SimBrief empty-dict quirk for missing XML nodes:
        "notams": {},
    }


@pytest.fixture
def sample_awc_metar_vfr() -> list[dict[str, Any]]:
    return [
        {
            "icaoId": "KORD",
            "reportTime": "2026-12-22 20:51:00",
            "rawOb": "KORD 222051Z 27015KT 10SM FEW050 05/M01 A3014",
            "temp": 5.0,
            "dewp": -1.0,
            "wdir": 270,
            "wspd": 15,
            "wgst": None,
            "visib": "10+",
            "altim": 1020.7,  # hPa -> ~30.14 inHg
            "fltCat": "VFR",
            "clouds": [{"cover": "FEW", "base": 5000}],
        }
    ]


@pytest.fixture
def sample_awc_metar_ifr() -> list[dict[str, Any]]:
    return [
        {
            "icaoId": "KSFO",
            "reportTime": "2026-12-22 20:56:00",
            "rawOb": "KSFO 222056Z 29018G24KT 2SM BR OVC007 13/12 A2998",
            "temp": 13.0,
            "dewp": 12.0,
            "wdir": 290,
            "wspd": 18,
            "wgst": 24,
            "visib": "2",
            "altim": 1015.2,
            "fltCat": "IFR",
            "clouds": [{"cover": "OVC", "base": 700}],
            "wxString": "BR",
        }
    ]


@pytest.fixture
def sample_awc_taf_triggers_123() -> list[dict[str, Any]]:
    return [
        {
            "icaoId": "KSFO",
            "issueTime": "2026-12-22 17:20:00",
            "validTimeFrom": 1798000000,
            "validTimeTo": 1798086400,
            "rawTAF": "TAF KSFO 221720Z 2218/2324 29015KT 4SM BR BKN012",
            "fcsts": [
                {
                    "timeFrom": 1798000000,
                    "timeTo": 1798086400,
                    "fcstChange": None,
                    "wdir": 290,
                    "wspd": 15,
                    "visib": "4",
                    "clouds": [{"cover": "BKN", "base": 1200}],
                }
            ],
        }
    ]


@pytest.fixture
def sample_datis_payload() -> list[dict[str, Any]]:
    return [
        {
            "airport": "KORD",
            "type": "combined",
            "code": "B",
            "datis": "ORD ATIS INFO B 2051Z. 27015KT 10SM FEW050 05/M01 A3014. ARR RWY 27L 27C. DEP RWY 28R.",
        }
    ]


@pytest.fixture
def sample_vatsim_atis_payload() -> list[dict[str, Any]]:
    return [
        {
            "callsign": "EGLL_ATIS",
            "atis_code": "K",
            "frequency": "128.075",
            "text_atis": [
                "HEATHROW INFORMATION KILO TIME 2050Z.",
                "LANDING RUNWAY 27L DEPARTING RUNWAY 27R.",
                "WIND 260/12KT CAVOK Q1018.",
            ],
        }
    ]
