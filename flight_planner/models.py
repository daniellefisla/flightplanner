"""Pydantic v2 domain models for SimBrief OFPs, live weather/ATIS, and flight planning.

Using typed Pydantic models everywhere is a Google ADK best practice: it keeps
tool contracts self-documenting, enforces validation on inputs/outputs, and
guarantees JSON-serializable structures for ADK session state.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


def normalize_icao(code: str) -> str:
    """Normalize and validate an ICAO/station identifier (3-4 alphanumeric chars)."""
    cleaned = code.strip().upper()
    if not cleaned or not (3 <= len(cleaned) <= 4) or not cleaned.isalnum():
        raise ValueError(
            f"Invalid airport/station identifier '{code}'. "
            "Expected a 3-4 character ICAO/FAA code such as 'KJFK', 'EGLL', or 'KSMO'."
        )
    return cleaned


class AirportNode(BaseModel):
    """Airport details extracted from a SimBrief Operational Flight Plan (OFP)."""

    icao_code: str = ""
    iata_code: str = ""
    name: str = ""
    elevation_ft: int | None = None
    planned_runway: str = ""
    metar: str = ""
    taf: str = ""
    trans_alt: str = ""


class AlternateInfo(BaseModel):
    """Alternate airport entry from a SimBrief OFP."""

    icao_code: str = ""
    name: str = ""
    distance_nm: float | None = None
    fuel_required: int | None = None
    planned_runway: str = ""
    metar: str = ""


class FuelBreakdown(BaseModel):
    """Planned fuel figures from SimBrief (in the OFP's weight units)."""

    units: str = "lbs"
    enroute_burn: int | None = None
    contingency: int | None = None
    alternate_burn: int | None = None
    reserve: int | None = None
    min_takeoff: int | None = None
    extra: int | None = None
    plan_takeoff: int | None = None
    taxi: int | None = None
    plan_ramp: int | None = None
    avg_fuel_flow: int | None = None


class WeightBreakdown(BaseModel):
    """Planned weights from SimBrief."""

    units: str = "lbs"
    oew: int | None = None
    payload: int | None = None
    est_zfw: int | None = None
    est_tow: int | None = None
    est_ldw: int | None = None
    pax_count: int | None = None
    cargo: int | None = None


class TimeBreakdown(BaseModel):
    """Planned flight times (in seconds and formatted HH:MM)."""

    est_time_enroute_sec: int | None = None
    est_block_sec: int | None = None
    sched_out: str = ""
    sched_in: str = ""
    est_time_enroute_hm: str = ""
    est_block_hm: str = ""


class DownloadLinks(BaseModel):
    """Direct SimBrief download URLs extracted from the OFP payload."""

    pdf_url: str | None = None
    msfs_pln_url: str | None = None
    msfs_format_name: str | None = None
    plan_html_url: str | None = None
    available_fms_formats: dict[str, str] = Field(default_factory=dict)


class NavlogFix(BaseModel):
    """Simplified navigation log waypoint for kneeboard rendering."""

    ident: str = ""
    name: str = ""
    via_airway: str = ""
    altitude_feet: int | None = None
    wind_dir: int | None = None
    wind_spd: int | None = None
    oat_c: int | None = None
    distance_nm: float | None = None
    time_leg_sec: int | None = None
    fuel_plan_onboard: int | None = None


class SimBriefOFP(BaseModel):
    """Normalized representation of a SimBrief Operational Flight Plan."""

    ofp_id: str = ""
    static_id: str = ""
    simbrief_user_id: str = ""
    airline: str = ""
    flight_number: str = ""
    callsign: str = ""
    flight_rules: str = "I"
    aircraft_icao: str = ""
    aircraft_name: str = ""
    airac_cycle: str = ""
    initial_altitude_ft: int | None = None
    route: str = ""
    route_distance_nm: float | None = None
    avg_wind_comp: int | None = None
    cost_index: str = ""
    units: str = "lbs"
    time_generated: str = ""
    origin: AirportNode = Field(default_factory=AirportNode)
    destination: AirportNode = Field(default_factory=AirportNode)
    alternates: list[AlternateInfo] = Field(default_factory=list)
    fuel: FuelBreakdown = Field(default_factory=FuelBreakdown)
    weights: WeightBreakdown = Field(default_factory=WeightBreakdown)
    times: TimeBreakdown = Field(default_factory=TimeBreakdown)
    downloads: DownloadLinks = Field(default_factory=DownloadLinks)
    navlog: list[NavlogFix] = Field(default_factory=list)
    atc_flightplan_text: str = ""
    plan_html: str = ""


class TrackedFlight(BaseModel):
    """Row stored in the local SQLite flight log."""

    id: int | None = None
    simbrief_user_id: str
    static_id: str = ""
    ofp_id: str = ""
    origin: str = ""
    destination: str = ""
    alternate: str = ""
    aircraft_icao: str = ""
    flight_rules: str = "I"
    route: str = ""
    initial_altitude: str = ""
    status: Literal["draft_url_created", "fetched"] = "fetched"
    dispatch_url: str = ""
    created_at: str = ""
    updated_at: str = ""


class FlightPlanRequest(BaseModel):
    """Parameters used to construct a SimBrief pre-filled dispatch URL."""

    origin: str
    destination: str
    aircraft_type: str = "A20N"
    flight_rules: Literal["IFR", "VFR"] = "IFR"
    alternate: str | None = None
    reserve_rule: str = "45"
    contingency_pct: str = "5"
    added_fuel: int | None = Field(default=None, ge=0)
    cruising_altitude: str | None = None
    route: str | None = None
    callsign: str | None = None
    static_id: str | None = None
    units: Literal["LBS", "KGS"] = "LBS"

    @field_validator("origin", "destination")
    @classmethod
    def _validate_airport(cls, value: str) -> str:
        return normalize_icao(value)

    @field_validator("alternate")
    @classmethod
    def _validate_alternate(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        # Allow comma-separated alternates like "KOAK,KSJC"
        parts = [normalize_icao(p) for p in value.split(",") if p.strip()]
        return ",".join(parts) if parts else None

    @field_validator("aircraft_type")
    @classmethod
    def _validate_aircraft(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not cleaned or len(cleaned) > 10:
            raise ValueError(
                f"Invalid aircraft ICAO code '{value}'. Examples: 'A20N', 'B738', 'C172'."
            )
        return cleaned


class FlightAssumptions(BaseModel):
    """Structured output of deterministic IFR/VFR flight planning assumptions."""

    origin: str
    destination: str
    aircraft_type: str
    flight_rules: Literal["IFR", "VFR"]
    simbrief_flightrules_code: Literal["i", "v"]
    alternate_required: bool
    alternate_reason: str
    suggested_alternate: str | None = None
    reserve_rule: str
    reserve_explanation: str
    contingency_pct: str
    added_fuel: int | None = None
    recommended_route: str
    recommended_altitude: str
    notes: list[str] = Field(default_factory=list)


class CloudLayer(BaseModel):
    """Single cloud layer from a METAR or TAF."""

    cover: str
    base_ft_agl: int | None = None
    cloud_type: str | None = None


class MetarReport(BaseModel):
    """Decoded METAR observation from NOAA aviationweather.gov."""

    icao: str
    raw_text: str
    observation_time: str = ""
    flight_category: str = "UNKNOWN"
    temp_c: float | None = None
    dewpoint_c: float | None = None
    wind_dir_deg: int | str | None = None
    wind_speed_kt: int | None = None
    wind_gust_kt: int | None = None
    visibility_sm: float | None = None
    visibility_raw: str = ""
    altimeter_inhg: float | None = None
    ceiling_ft_agl: int | None = None
    clouds: list[CloudLayer] = Field(default_factory=list)
    wx_string: str = ""


class TafPeriod(BaseModel):
    """Single forecast period inside a TAF."""

    change_indicator: str = "BASE"
    time_from: int | None = None
    time_to: int | None = None
    probability: int | None = None
    wind_dir_deg: int | str | None = None
    wind_speed_kt: int | None = None
    wind_gust_kt: int | None = None
    visibility_sm: float | None = None
    ceiling_ft_agl: int | None = None
    wx_string: str = ""
    clouds: list[CloudLayer] = Field(default_factory=list)


class TafReport(BaseModel):
    """Decoded TAF forecast from NOAA aviationweather.gov."""

    icao: str
    raw_text: str
    issue_time: str = ""
    valid_from: int | None = None
    valid_to: int | None = None
    periods: list[TafPeriod] = Field(default_factory=list)


class AtisBroadcast(BaseModel):
    """Single ATIS broadcast entry from FAA D-ATIS, VATSIM, or METAR fallback."""

    icao: str
    source: Literal["faa_datis", "vatsim_atis", "metar_fallback"]
    broadcast_type: str = "combined"
    atis_code: str = ""
    callsign: str = ""
    frequency: str = ""
    text: str = ""
    note: str = ""
