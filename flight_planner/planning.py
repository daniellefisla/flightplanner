"""Deterministic aviation flight planning logic and kneeboard formatting.

Keeping regulatory heuristics (FAA 1-2-3 rule, fuel reserve defaults, VMC/IMC
classification, runway headwind calculation) in pure, unit-tested Python functions
prevents LLM hallucinations and demonstrates a core Google ADK design pattern:
let the LLM orchestrate conversation, and let deterministic tools do the math.
"""

from __future__ import annotations

import math
import re
from typing import Literal

from .config import SIM_ONLY_DISCLAIMER
from .models import (
    CloudLayer,
    FlightAssumptions,
    MetarReport,
    SimBriefOFP,
    TafReport,
    normalize_icao,
)
from .observability.tracing import set_safe_span_attributes, start_custom_span

# Common General Aviation / light aircraft ICAO codes used in MSFS2024
GA_AIRCRAFT_TYPES: frozenset[str] = frozenset(
    {
        "C152",
        "C172",
        "C182",
        "C208",
        "SR22",
        "DA40",
        "DA62",
        "PA28",
        "BE36",
        "BE58",
        "TBM9",
        "PC12",
        "VL3",
        "XCUB",
        "DR40",
    }
)

# Common fallback nearby alternates for popular MSFS hub airports (teaching convenience)
DEFAULT_NEARBY_ALTERNATES: dict[str, str] = {
    "KJFK": "KEWR",
    "KLGA": "KEWR",
    "KEWR": "KJFK",
    "KBOS": "KPVD",
    "KORD": "KMKE",
    "KMDW": "KORD",
    "KATL": "KBHM",
    "KMIA": "KFLL",
    "KFLL": "KMIA",
    "KDFW": "KDAL",
    "KIAH": "KHOU",
    "KDEN": "KCOS",
    "KLAX": "KONT",
    "KSFO": "KOAK",
    "KOAK": "KSJC",
    "KSEA": "KPDX",
    "KLAS": "KPHX",
    "KPHX": "KTUS",
    "EGLL": "EGKK",
    "EGKK": "EGSS",
    "LFPG": "LFPO",
    "EDDF": "EDDK",
    "EHAM": "EHRD",
    "CYYZ": "CYHM",
    "CYVR": "CYYJ",
    "RJTT": "RJAA",
    "YSSY": "YMML",
}


def compute_ceiling_ft(clouds: list[CloudLayer]) -> int | None:
    """Return lowest ceiling (BKN, OVC, or VV) in feet AGL, or None if no ceiling."""
    ceilings = [
        layer.base_ft_agl
        for layer in clouds
        if layer.cover.upper() in {"BKN", "OVC", "VV"}
        and layer.base_ft_agl is not None
    ]
    return min(ceilings) if ceilings else None


def classify_flight_category(
    ceiling_ft_agl: int | None, visibility_sm: float | None
) -> Literal["VFR", "MVFR", "IFR", "LIFR", "UNKNOWN"]:
    """Classify aviation flight category using standard FAA/NOAA thresholds.

    - LIFR: ceiling < 500 ft AGL OR visibility < 1 SM
    - IFR:  ceiling 500-<1000 ft AGL OR visibility 1-<3 SM
    - MVFR: ceiling 1000-3000 ft AGL OR visibility 3-5 SM
    - VFR:  ceiling > 3000 ft AGL (or no ceiling) AND visibility > 5 SM
    """
    if ceiling_ft_agl is None and visibility_sm is None:
        return "UNKNOWN"

    if (ceiling_ft_agl is not None and ceiling_ft_agl < 500) or (
        visibility_sm is not None and visibility_sm < 1.0
    ):
        return "LIFR"
    if (ceiling_ft_agl is not None and ceiling_ft_agl < 1000) or (
        visibility_sm is not None and visibility_sm < 3.0
    ):
        return "IFR"
    if (ceiling_ft_agl is not None and ceiling_ft_agl <= 3000) or (
        visibility_sm is not None and visibility_sm <= 5.0
    ):
        return "MVFR"
    return "VFR"


def evaluate_faa_123_rule(
    metar: MetarReport | None = None,
    taf: TafReport | None = None,
) -> tuple[bool, str]:
    """Evaluate the FAA 1-2-3 rule (14 CFR 91.169) for IFR alternate requirement.

    Under the 1-2-3 rule, an IFR alternate airport is required unless, from
    1 hour before to 1 hour after ETA, the forecast/weather shows:
      - Ceiling at least 2,000 ft AGL, AND
      - Visibility at least 3 statute miles.

    Returns ``(alternate_required, explanation)``.
    """
    if taf and taf.periods:
        lowest_ceiling: int | None = None
        lowest_vis: float | None = None
        for period in taf.periods:
            if period.ceiling_ft_agl is not None:
                lowest_ceiling = (
                    period.ceiling_ft_agl
                    if lowest_ceiling is None
                    else min(lowest_ceiling, period.ceiling_ft_agl)
                )
            if period.visibility_sm is not None:
                lowest_vis = (
                    period.visibility_sm
                    if lowest_vis is None
                    else min(lowest_vis, period.visibility_sm)
                )

        if (lowest_ceiling is not None and lowest_ceiling < 2000) or (
            lowest_vis is not None and lowest_vis < 3.0
        ):
            reasons = []
            if lowest_ceiling is not None and lowest_ceiling < 2000:
                reasons.append(f"TAF ceiling {lowest_ceiling} ft AGL (< 2,000 ft)")
            if lowest_vis is not None and lowest_vis < 3.0:
                reasons.append(f"TAF visibility {lowest_vis:g} SM (< 3 SM)")
            return (
                True,
                f"FAA 1-2-3 rule requires an IFR alternate: {'; '.join(reasons)}.",
            )
        return (
            False,
            "FAA 1-2-3 rule: TAF indicates ceilings >= 2,000 ft AGL and visibility >= 3 SM; "
            "alternate not strictly required (still optional for extra safety margin).",
        )

    if metar:
        ceil = metar.ceiling_ft_agl
        vis = metar.visibility_sm
        if (ceil is not None and ceil < 2000) or (vis is not None and vis < 3.0):
            reasons = []
            if ceil is not None and ceil < 2000:
                reasons.append(f"METAR ceiling {ceil} ft AGL (< 2,000 ft)")
            if vis is not None and vis < 3.0:
                reasons.append(f"METAR visibility {vis:g} SM (< 3 SM)")
            return (
                True,
                f"No TAF available; current METAR triggers FAA 1-2-3 alternate requirement: "
                f"{'; '.join(reasons)}.",
            )
        return (
            True,
            "No TAF available at destination—by FAA 1-2-3 best practice, plan an IFR "
            "alternate whenever destination lacks a valid TAF (current METAR is VFR/above minimums).",
        )

    return (
        True,
        "Destination weather not yet verified; defaulting to planning an IFR alternate "
        "per conservative FAA 1-2-3 dispatch policy.",
    )


def evaluate_vfr_feasibility(
    origin_metar: MetarReport | None,
    dest_metar: MetarReport | None,
) -> dict[str, object]:
    """Check whether VMC exists at origin and destination for a requested VFR flight."""
    issues: list[str] = []
    warnings: list[str] = []

    for label, report in (("Origin", origin_metar), ("Destination", dest_metar)):
        if report is None:
            warnings.append(f"{label}: Live METAR unavailable; verify VMC visually in MSFS2024.")
            continue
        cat = report.flight_category.upper()
        if cat in {"IFR", "LIFR"}:
            issues.append(
                f"{label} ({report.icao}) is currently {cat} "
                f"(ceiling={report.ceiling_ft_agl} ft, vis={report.visibility_raw or report.visibility_sm} SM) "
                "— VFR flight is NOT recommended; consider switching to IFR."
            )
        elif cat == "MVFR":
            warnings.append(
                f"{label} ({report.icao}) is Marginal VFR (MVFR) "
                f"(ceiling={report.ceiling_ft_agl} ft, vis={report.visibility_raw or report.visibility_sm} SM) "
                "— exercise caution or file IFR."
            )

    return {
        "vfr_feasible": len(issues) == 0,
        "status": "IMC_BLOCKER" if issues else ("MVFR_CAUTION" if warnings else "VMC_OK"),
        "issues": issues,
        "warnings": warnings,
    }


def recommend_runway_from_wind(
    runway_idents: list[str],
    wind_dir_deg: int | str | None,
    wind_speed_kt: int | None,
) -> dict[str, object]:
    """Recommend the best runway from a list of runway identifiers given live surface winds.

    Runway identifiers like ``"09L"`` or ``"27R"`` represent magnetic headings of
    90° and 270°. Maximizes headwind component = ``wspd * cos(wind_dir - rwy_hdg)``.
    """
    if not runway_idents:
        return {"recommended_runway": None, "reason": "No runway data available."}

    if wind_speed_kt is None or wind_speed_kt <= 3 or wind_dir_deg in (None, "VRB", 0):
        return {
            "recommended_runway": runway_idents[0],
            "headwind_kt": 0.0,
            "crosswind_kt": 0.0,
            "reason": "Winds calm or variable (<= 3 kt); any published active runway is suitable.",
        }

    try:
        wdir = int(wind_dir_deg)
    except (TypeError, ValueError):
        return {
            "recommended_runway": runway_idents[0],
            "reason": f"Variable wind direction ({wind_dir_deg}); check ATIS for active runway.",
        }

    best_rwy: str | None = None
    best_headwind = -999.0
    best_crosswind = 0.0

    for ident in runway_idents:
        match = re.match(r"^(\d{1,2})[LCR]?$", ident.strip().upper())
        if not match:
            continue
        rwy_num = int(match.group(1))
        if not (1 <= rwy_num <= 36):
            continue
        rwy_hdg = rwy_num * 10
        angle_rad = math.radians(wdir - rwy_hdg)
        headwind = round(wind_speed_kt * math.cos(angle_rad), 1)
        crosswind = round(abs(wind_speed_kt * math.sin(angle_rad)), 1)
        if headwind > best_headwind:
            best_headwind = headwind
            best_crosswind = crosswind
            best_rwy = ident.strip().upper()

    if best_rwy is None:
        return {"recommended_runway": None, "reason": "Could not parse numeric runway headings."}

    return {
        "recommended_runway": best_rwy,
        "headwind_kt": best_headwind,
        "crosswind_kt": best_crosswind,
        "reason": (
            f"Runway {best_rwy} aligns best with winds {wdir:03d}/{wind_speed_kt} kt "
            f"(headwind {best_headwind:+.1f} kt, crosswind {best_crosswind:.1f} kt)."
        ),
    }


def compute_flight_assumptions(
    *,
    origin: str,
    destination: str,
    aircraft_type: str = "A20N",
    flight_rules: Literal["IFR", "VFR"] = "IFR",
    night_vfr: bool = False,
    alternate_required: bool | None = None,
    alternate_reason: str | None = None,
    alternate: str | None = None,
    cruising_altitude: str | None = None,
    contingency_pct: str | None = None,
    reserve_rule: str | None = None,
    added_fuel: int | None = None,
    route: str | None = None,
) -> FlightAssumptions:
    """Compute realistic IFR or VFR SimBrief dispatch defaults and explanations."""
    orig = normalize_icao(origin)
    dest = normalize_icao(destination)
    acft = aircraft_type.strip().upper() or "A20N"
    rules: Literal["IFR", "VFR"] = "VFR" if flight_rules.upper() == "VFR" else "IFR"
    is_ga = acft in GA_AIRCRAFT_TYPES
    notes: list[str] = [SIM_ONLY_DISCLAIMER]

    with start_custom_span(
        "flight_planner.planning.compute_assumptions",
        attributes={
            "flight.origin": orig,
            "flight.destination": dest,
            "flight.aircraft": acft,
            "flight.rules": rules,
        },
    ) as span:
        if rules == "VFR":
            sb_code: Literal["i", "v"] = "v"
            alt_req = False
            alt_why = "VFR flights do not require a filed alternate airport."
            suggested_altn = normalize_icao(alternate) if alternate else None
            resv = reserve_rule or ("45" if night_vfr else "30")
            resv_why = (
                "FAA 14 CFR 91.151 Night VFR minimum reserve (45 minutes)."
                if resv == "45"
                else "FAA 14 CFR 91.151 Day VFR minimum reserve (30 minutes)."
            )
            cont = contingency_pct if contingency_pct is not None else "0"
            rec_route = (route or "").strip().upper() or "DCT"
            rec_alt = (cruising_altitude or "").strip().upper() or ("5500" if is_ga else "7500")
            notes.append(
                "SimBrief VFR tip: SimBrief's routing engine is primarily IFR-oriented; "
                "using `route=DCT` (or simple VOR/visual waypoints) works cleanly for VFR."
            )
            notes.append(
                "Verify VMC at both departure and destination before departing VFR, "
                "and use hemispheric VFR altitudes (eastbound odd + 500 ft, westbound even + 500 ft)."
            )
        else:
            sb_code = "i"
            alt_req = True if alternate_required is None else alternate_required
            alt_why = (
                alternate_reason
                or "FAA 1-2-3 rule (14 CFR 91.169): IFR alternate recommended unless destination "
                "TAF is >= 2,000 ft ceiling and >= 3 SM visibility within +/-1 hr of ETA."
            )
            if alternate:
                suggested_altn = normalize_icao(alternate)
            elif alt_req:
                suggested_altn = DEFAULT_NEARBY_ALTERNATES.get(dest)
                if suggested_altn == orig:
                    suggested_altn = None
                if suggested_altn is None:
                    notes.append(
                        f"Leave `altn` blank in SimBrief to let SimBrief auto-select the best "
                        f"nearby IFR alternate for {dest}."
                    )
            else:
                suggested_altn = None

            resv = reserve_rule or "45"
            resv_why = (
                "FAA 14 CFR 91.167 IFR fuel reserve (45 minutes at normal cruise)."
                if resv == "45"
                else f"Custom SimBrief reserve policy `{resv}`."
            )
            cont = contingency_pct if contingency_pct is not None else "5"
            rec_route = (route or "").strip().upper() or "AUTO"
            if cruising_altitude and cruising_altitude.strip():
                rec_alt = cruising_altitude.strip().upper()
            elif is_ga:
                rec_alt = "9000"
            else:
                rec_alt = "AUTO"
            if rec_route == "AUTO":
                notes.append(
                    "Leaving route blank lets SimBrief pick the current AIRAC preferred IFR route."
                )

        set_safe_span_attributes(
            span,
            {
                "flight.alternate_required": alt_req,
                "flight.reserve_rule": resv,
                "flight.recommended_route": rec_route,
            },
        )
        return FlightAssumptions(
            origin=orig,
            destination=dest,
            aircraft_type=acft,
            flight_rules=rules,
            simbrief_flightrules_code=sb_code,
            alternate_required=alt_req,
            alternate_reason=alt_why,
            suggested_alternate=suggested_altn,
            reserve_rule=resv,
            reserve_explanation=resv_why,
            contingency_pct=cont,
            added_fuel=added_fuel,
            recommended_route=rec_route,
            recommended_altitude=rec_alt,
            notes=notes,
        )


def format_seconds_hm(seconds: int | None) -> str:
    """Format seconds into ``HH:MM``."""
    if seconds is None or seconds < 0:
        return "N/A"
    hours, rem = divmod(seconds, 3600)
    minutes = rem // 60
    return f"{hours:02d}:{minutes:02d}"


def render_kneeboard_txt(ofp: SimBriefOFP) -> str:
    """Render a clean, cockpit-ready MSFS2024 kneeboard briefing `.txt` from an OFP."""
    altn_str = ", ".join(
        f"{a.icao_code} ({a.planned_runway or 'RWY TBD'})" for a in ofp.alternates if a.icao_code
    ) or "NONE"
    units = ofp.units.upper()

    lines: list[str] = [
        "=" * 74,
        "  MSFS2024 PILOT KNEEBOARD BRIEFING  (SIMBRIEF OFP)",
        "  " + SIM_ONLY_DISCLAIMER,
        "=" * 74,
        f"  Callsign / Flt : {ofp.callsign or f'{ofp.airline}{ofp.flight_number}' or 'N/A'}   "
        f"Rules: {'VFR' if ofp.flight_rules.upper() == 'V' else 'IFR'}   "
        f"AIRAC: {ofp.airac_cycle or 'N/A'}",
        f"  Aircraft       : {ofp.aircraft_icao} ({ofp.aircraft_name or 'N/A'})",
        f"  OFP ID         : {ofp.ofp_id or 'N/A'}   Static ID: {ofp.static_id or 'N/A'}",
        f"  Route Pair     : {ofp.origin.icao_code} (RWY {ofp.origin.planned_runway or 'TBD'}) "
        f"--> {ofp.destination.icao_code} (RWY {ofp.destination.planned_runway or 'TBD'})",
        f"  Alternates     : {altn_str}",
        f"  Init Altitude  : {ofp.initial_altitude_ft or 'AUTO'} ft   "
        f"Distance: {ofp.route_distance_nm or 'N/A'} NM   "
        f"ETE: {ofp.times.est_time_enroute_hm or format_seconds_hm(ofp.times.est_time_enroute_sec)}",
        "-" * 74,
        "  ROUTE",
        "-" * 74,
        f"  {ofp.route or 'DCT'}",
        "-" * 74,
        f"  FUEL SUMMARY ({units})",
        "-" * 74,
        f"  Trip / Enroute : {ofp.fuel.enroute_burn if ofp.fuel.enroute_burn is not None else 'N/A'}",
        f"  Contingency    : {ofp.fuel.contingency if ofp.fuel.contingency is not None else 'N/A'}",
        f"  Alternate      : {ofp.fuel.alternate_burn if ofp.fuel.alternate_burn is not None else 'N/A'}",
        f"  Final Reserve  : {ofp.fuel.reserve if ofp.fuel.reserve is not None else 'N/A'}",
        f"  Extra Fuel     : {ofp.fuel.extra if ofp.fuel.extra is not None else 'N/A'}",
        f"  Taxi Fuel      : {ofp.fuel.taxi if ofp.fuel.taxi is not None else 'N/A'}",
        f"  BLOCK / RAMP   : {ofp.fuel.plan_ramp if ofp.fuel.plan_ramp is not None else 'N/A'} {units}",
        f"  TAKEOFF FUEL   : {ofp.fuel.plan_takeoff if ofp.fuel.plan_takeoff is not None else 'N/A'} {units}",
        "-" * 74,
        f"  WEIGHTS ({units})",
        "-" * 74,
        f"  Pax / Cargo    : {ofp.weights.pax_count if ofp.weights.pax_count is not None else 'N/A'} pax / "
        f"{ofp.weights.cargo if ofp.weights.cargo is not None else 'N/A'} {units}",
        f"  ZFW / TOW / LDW: {ofp.weights.est_zfw or 'N/A'} / "
        f"{ofp.weights.est_tow or 'N/A'} / {ofp.weights.est_ldw or 'N/A'}",
        "-" * 74,
        "  SIMBRIEF WEATHER SNAPSHOT (Verify against live ATIS/METAR before flight)",
        "-" * 74,
        f"  ORIG METAR: {ofp.origin.metar or 'N/A'}",
        f"  ORIG TAF  : {ofp.origin.taf or 'N/A'}",
        f"  DEST METAR: {ofp.destination.metar or 'N/A'}",
        f"  DEST TAF  : {ofp.destination.taf or 'N/A'}",
    ]

    if ofp.navlog:
        lines.extend(
            [
                "-" * 74,
                "  NAVLOG HIGHLIGHTS",
                "-" * 74,
                f"  {'FIX':<10} {'AIRWAY':<10} {'ALT(ft)':<10} {'WIND':<10} {'DIST(NM)':<10} {'EFOB'}",
            ]
        )
        for fix in ofp.navlog[:40]:
            wind = (
                f"{fix.wind_dir:03d}/{fix.wind_spd:02d}"
                if fix.wind_dir is not None and fix.wind_spd is not None
                else "N/A"
            )
            alt = str(fix.altitude_feet) if fix.altitude_feet is not None else "N/A"
            dist = f"{fix.distance_nm:.1f}" if fix.distance_nm is not None else "N/A"
            efob = str(fix.fuel_plan_onboard) if fix.fuel_plan_onboard is not None else "N/A"
            lines.append(
                f"  {fix.ident:<10} {fix.via_airway or 'DCT':<10} {alt:<10} {wind:<10} {dist:<10} {efob}"
            )
        if len(ofp.navlog) > 40:
            lines.append(f"  ... ({len(ofp.navlog) - 40} additional waypoints omitted)")

    if ofp.atc_flightplan_text:
        lines.extend(
            [
                "-" * 74,
                "  ICAO ATC FLIGHT PLAN",
                "-" * 74,
                f"  {ofp.atc_flightplan_text}",
            ]
        )

    lines.append("=" * 74)
    return "\n".join(lines) + "\n"
