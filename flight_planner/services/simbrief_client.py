"""Async SimBrief client for reading OFPs, downloading artifacts, and building HITL dispatch URLs.

Key SimBrief API architecture notes (see `idea.md`):
- READ:  Public JSON endpoint `https://www.simbrief.com/api/xml.fetcher.php?userid={ID}&json=1`
         (also accepts `username=...` and `&static_id=...`). Requires NO API key.
- WRITE: SimBrief intentionally disallows headless server-side OFP generation to enforce
         Navigraph/AIRAC licensing. Instead, we generate officially supported pre-filled
         URLs at `https://dispatch.simbrief.com/options/custom?...` (for new flights or
         conversational edits) and `https://www.simbrief.com/system/dispatch.php?editflight=last&static_id=...`
         for Human-in-the-Loop (HITL) confirmation in the pilot's browser.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode, urljoin

import httpx

from ..config import (
    HTTP_USER_AGENT,
    SIMBRIEF_DISPATCH_CUSTOM_URL,
    SIMBRIEF_DISPATCH_EDIT_URL,
    SIMBRIEF_FETCH_URL,
    get_http_timeout,
)
from ..models import (
    AirportNode,
    AlternateInfo,
    DownloadLinks,
    FlightPlanRequest,
    FuelBreakdown,
    NavlogFix,
    SimBriefOFP,
    TimeBreakdown,
    WeightBreakdown,
)
from ..observability.logging import log_event
from ..observability.redaction import pseudonymize_identifier
from ..observability.tracing import set_safe_span_attributes, start_custom_span
from ..planning import format_seconds_hm

logger = logging.getLogger("flight_planner.services.simbrief_client")


class SimBriefError(RuntimeError):
    """Raised when SimBrief returns an API error or unreachable resource."""


def _as_str(value: Any) -> str:
    """Safely coerce SimBrief JSON values to string.

    SimBrief's XML-to-JSON serializer emits empty XML tags as `{}` instead of `""`.
    """
    if value is None or isinstance(value, (dict, list)):
        return ""
    return str(value).strip()


def _as_int(value: Any) -> int | None:
    text = _as_str(value)
    if not text:
        return None
    try:
        return int(round(float(text)))
    except ValueError:
        return None


def _as_float(value: Any) -> float | None:
    text = _as_str(value)
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _resolve_link(directory: str, link: str) -> str | None:
    """Resolve a SimBrief relative filename or full URL against a base directory."""
    clean_link = link.strip()
    if not clean_link:
        return None
    if clean_link.startswith(("http://", "https://")):
        return clean_link
    clean_dir = directory.strip()
    if not clean_dir:
        return None
    if not clean_dir.endswith("/"):
        clean_dir += "/"
    return urljoin(clean_dir, clean_link)


def generate_static_id(origin: str, destination: str, prefix: str = "ADK") -> str:
    """Generate a SimBrief-safe `static_id` (alphanumeric + underscores)."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    raw = f"{prefix}_{origin.upper()}_{destination.upper()}_{ts}"
    return re.sub(r"[^A-Za-z0-9_]", "_", raw)


def parse_simbrief_ofp(payload: dict[str, Any], *, simbrief_user_id: str = "") -> SimBriefOFP:
    """Parse raw `xml.fetcher.php?json=1` JSON into a strongly typed `SimBriefOFP`."""
    fetch_block = payload.get("fetch")
    if isinstance(fetch_block, dict):
        status = _as_str(fetch_block.get("status"))
        if status and status.lower() != "success":
            raise SimBriefError(f"SimBrief API returned an error: {status}")

    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    general = payload.get("general") if isinstance(payload.get("general"), dict) else {}
    origin_raw = payload.get("origin") if isinstance(payload.get("origin"), dict) else {}
    dest_raw = payload.get("destination") if isinstance(payload.get("destination"), dict) else {}
    aircraft_raw = payload.get("aircraft") if isinstance(payload.get("aircraft"), dict) else {}
    fuel_raw = payload.get("fuel") if isinstance(payload.get("fuel"), dict) else {}
    weights_raw = payload.get("weights") if isinstance(payload.get("weights"), dict) else {}
    times_raw = payload.get("times") if isinstance(payload.get("times"), dict) else {}
    weather_raw = payload.get("weather") if isinstance(payload.get("weather"), dict) else {}
    atc_raw = payload.get("atc") if isinstance(payload.get("atc"), dict) else {}
    files_raw = payload.get("files") if isinstance(payload.get("files"), dict) else {}
    fms_raw = payload.get("fms_downloads") if isinstance(payload.get("fms_downloads"), dict) else {}
    text_raw = payload.get("text") if isinstance(payload.get("text"), dict) else {}

    units = _as_str(params.get("units")) or "lbs"
    resolved_user_id = simbrief_user_id or _as_str(params.get("user_id")) or _as_str(
        fetch_block.get("userid") if isinstance(fetch_block, dict) else ""
    )

    origin = AirportNode(
        icao_code=_as_str(origin_raw.get("icao_code")).upper(),
        iata_code=_as_str(origin_raw.get("iata_code")).upper(),
        name=_as_str(origin_raw.get("name")),
        elevation_ft=_as_int(origin_raw.get("elevation")),
        planned_runway=_as_str(origin_raw.get("plan_rwy")),
        metar=_as_str(origin_raw.get("metar")) or _as_str(weather_raw.get("orig_metar")),
        taf=_as_str(origin_raw.get("taf")) or _as_str(weather_raw.get("orig_taf")),
        trans_alt=_as_str(origin_raw.get("trans_alt")),
    )

    destination = AirportNode(
        icao_code=_as_str(dest_raw.get("icao_code")).upper(),
        iata_code=_as_str(dest_raw.get("iata_code")).upper(),
        name=_as_str(dest_raw.get("name")),
        elevation_ft=_as_int(dest_raw.get("elevation")),
        planned_runway=_as_str(dest_raw.get("plan_rwy")),
        metar=_as_str(dest_raw.get("metar")) or _as_str(weather_raw.get("dest_metar")),
        taf=_as_str(dest_raw.get("taf")) or _as_str(weather_raw.get("dest_taf")),
        trans_alt=_as_str(dest_raw.get("trans_alt")),
    )

    # Alternate can be a dict (single alternate), list of dicts, or empty dict `{}`.
    alternates: list[AlternateInfo] = []
    altn_raw = payload.get("alternate")
    altn_items: list[dict[str, Any]] = []
    if isinstance(altn_raw, list):
        altn_items = [item for item in altn_raw if isinstance(item, dict)]
    elif isinstance(altn_raw, dict) and _as_str(altn_raw.get("icao_code")):
        altn_items = [altn_raw]

    for item in altn_items:
        icao = _as_str(item.get("icao_code")).upper()
        if not icao:
            continue
        alternates.append(
            AlternateInfo(
                icao_code=icao,
                name=_as_str(item.get("name")),
                distance_nm=_as_float(item.get("distance")),
                fuel_required=_as_int(item.get("burn") or item.get("fuel_required")),
                planned_runway=_as_str(item.get("plan_rwy")),
                metar=_as_str(item.get("metar")),
            )
        )

    fuel = FuelBreakdown(
        units=units,
        enroute_burn=_as_int(fuel_raw.get("enroute_burn")),
        contingency=_as_int(fuel_raw.get("contingency")),
        alternate_burn=_as_int(fuel_raw.get("alternate_burn")),
        reserve=_as_int(fuel_raw.get("reserve")),
        min_takeoff=_as_int(fuel_raw.get("min_takeoff")),
        extra=_as_int(fuel_raw.get("extra")),
        plan_takeoff=_as_int(fuel_raw.get("plan_takeoff")),
        taxi=_as_int(fuel_raw.get("taxi")),
        plan_ramp=_as_int(fuel_raw.get("plan_ramp")),
        avg_fuel_flow=_as_int(fuel_raw.get("avg_fuel_flow")),
    )

    weights = WeightBreakdown(
        units=units,
        oew=_as_int(weights_raw.get("oew")),
        payload=_as_int(weights_raw.get("payload")),
        est_zfw=_as_int(weights_raw.get("est_zfw")),
        est_tow=_as_int(weights_raw.get("est_tow")),
        est_ldw=_as_int(weights_raw.get("est_ldw")),
        pax_count=_as_int(weights_raw.get("pax_count")),
        cargo=_as_int(weights_raw.get("cargo")),
    )

    ete_sec = _as_int(times_raw.get("est_time_enroute"))
    blk_sec = _as_int(times_raw.get("est_block"))
    times = TimeBreakdown(
        est_time_enroute_sec=ete_sec,
        est_block_sec=blk_sec,
        sched_out=_as_str(times_raw.get("sched_out")),
        sched_in=_as_str(times_raw.get("sched_in")),
        est_time_enroute_hm=format_seconds_hm(ete_sec),
        est_block_hm=format_seconds_hm(blk_sec),
    )

    # Extract download URLs (PDF, HTML, MSFS2024 / MSFS2020 .pln, and all FMS formats)
    files_dir = _as_str(files_raw.get("directory"))
    fms_dir = _as_str(fms_raw.get("directory")) or files_dir

    pdf_entry = files_raw.get("pdf") if isinstance(files_raw.get("pdf"), dict) else {}
    pdf_url = _resolve_link(files_dir, _as_str(pdf_entry.get("link")))
    if not pdf_url and isinstance(fms_raw.get("pdf"), dict):
        pdf_url = _resolve_link(fms_dir, _as_str(fms_raw["pdf"].get("link")))

    plan_html_entry = (
        files_raw.get("plan_html") if isinstance(files_raw.get("plan_html"), dict) else {}
    )
    plan_html_url = _resolve_link(files_dir, _as_str(plan_html_entry.get("link")))

    available_fms: dict[str, str] = {}
    for fmt_key, fmt_val in fms_raw.items():
        if fmt_key == "directory" or not isinstance(fmt_val, dict):
            continue
        url = _resolve_link(fms_dir, _as_str(fmt_val.get("link")))
        if url:
            available_fms[fmt_key] = url

    # Prefer MSFS 2024 (`mfs24` / `msfs24`) when present, otherwise standard `mfs` (.pln)
    msfs_pln_url: str | None = None
    msfs_format_name: str | None = None
    for candidate_key in ("mfs24", "msfs24", "mfs", "msfs"):
        entry = fms_raw.get(candidate_key)
        if isinstance(entry, dict):
            resolved = _resolve_link(fms_dir, _as_str(entry.get("link")))
            if resolved:
                msfs_pln_url = resolved
                msfs_format_name = _as_str(entry.get("name")) or candidate_key
                break

    downloads = DownloadLinks(
        pdf_url=pdf_url,
        msfs_pln_url=msfs_pln_url,
        msfs_format_name=msfs_format_name,
        plan_html_url=plan_html_url,
        available_fms_formats=available_fms,
    )

    # Parse navlog fixes
    navlog_fixes: list[NavlogFix] = []
    navlog_raw = payload.get("navlog")
    fix_list: list[Any] = []
    if isinstance(navlog_raw, dict):
        raw_fixes = navlog_raw.get("fix")
        if isinstance(raw_fixes, list):
            fix_list = raw_fixes
        elif isinstance(raw_fixes, dict):
            fix_list = [raw_fixes]
    elif isinstance(navlog_raw, list):
        fix_list = navlog_raw

    for fix in fix_list:
        if not isinstance(fix, dict):
            continue
        navlog_fixes.append(
            NavlogFix(
                ident=_as_str(fix.get("ident")),
                name=_as_str(fix.get("name")),
                via_airway=_as_str(fix.get("via_airway")),
                altitude_feet=_as_int(fix.get("altitude_feet")),
                wind_dir=_as_int(fix.get("wind_dir")),
                wind_spd=_as_int(fix.get("wind_spd")),
                oat_c=_as_int(fix.get("oat")),
                distance_nm=_as_float(fix.get("distance")),
                time_leg_sec=_as_int(fix.get("time_leg")),
                fuel_plan_onboard=_as_int(fix.get("fuel_plan_onboard")),
            )
        )

    atc_text = _as_str(atc_raw.get("flightplan_text"))
    explicit_rules = _as_str(atc_raw.get("flight_rules")) or _as_str(general.get("flight_rules"))
    if explicit_rules:
        flight_rules = explicit_rules[0].upper()
    else:
        fpl_match = re.search(r"\(FPL-[A-Z0-9]+-([IVYZ])[SNGMX]\b", atc_text.upper())
        flight_rules = fpl_match.group(1) if fpl_match else "I"

    return SimBriefOFP(
        ofp_id=_as_str(params.get("request_id")) or _as_str(general.get("ofp_id")),
        static_id=_as_str(params.get("static_id")),
        simbrief_user_id=resolved_user_id,
        airline=_as_str(general.get("icao_airline")),
        flight_number=_as_str(general.get("flight_number")),
        callsign=_as_str(atc_raw.get("callsign"))
        or f"{_as_str(general.get('icao_airline'))}{_as_str(general.get('flight_number'))}",
        flight_rules=flight_rules,
        aircraft_icao=_as_str(aircraft_raw.get("icaocode") or aircraft_raw.get("icao_code")).upper(),
        aircraft_name=_as_str(aircraft_raw.get("name")),
        airac_cycle=_as_str(params.get("airac")) or _as_str(general.get("airac")),
        initial_altitude_ft=_as_int(general.get("initial_altitude")),
        route=_as_str(general.get("route")),
        route_distance_nm=_as_float(general.get("route_distance") or general.get("air_distance")),
        avg_wind_comp=_as_int(general.get("avg_wind_comp")),
        cost_index=_as_str(general.get("costindex")),
        units=units,
        time_generated=_as_str(params.get("time_generated")),
        origin=origin,
        destination=destination,
        alternates=alternates,
        fuel=fuel,
        weights=weights,
        times=times,
        downloads=downloads,
        navlog=navlog_fixes,
        atc_flightplan_text=_as_str(atc_raw.get("flightplan_text")),
        plan_html=_as_str(text_raw.get("plan_html")),
    )


def build_simbrief_dispatch_url(request: FlightPlanRequest) -> tuple[str, str]:
    """Build a pre-filled SimBrief custom dispatch URL and return ``(url, static_id)``.

    Uses SimBrief's official URL parameters:
    `orig`, `dest`, `type`, `flightrules` (`i` or `v`), `altn`, `resvrule`,
    `contpct`, `addedfuel`, `route`, `alt`, `callsign`, `units`, and `static_id`.
    """
    static_id = request.static_id or generate_static_id(request.origin, request.destination)
    params: dict[str, str] = {
        "orig": request.origin,
        "dest": request.destination,
        "type": request.aircraft_type,
        "flightrules": "v" if request.flight_rules == "VFR" else "i",
        "resvrule": request.reserve_rule,
        "contpct": request.contingency_pct,
        "units": request.units,
        "static_id": static_id,
    }
    if request.alternate:
        params["altn"] = request.alternate
    if request.added_fuel is not None and request.added_fuel > 0:
        params["addedfuel"] = str(request.added_fuel)
    if request.route and request.route.strip().upper() != "AUTO":
        params["route"] = request.route.strip().upper()
    if request.cruising_altitude and request.cruising_altitude.strip().upper() != "AUTO":
        params["alt"] = request.cruising_altitude.strip().upper()
    if request.callsign and request.callsign.strip():
        params["callsign"] = request.callsign.strip().upper()

    return f"{SIMBRIEF_DISPATCH_CUSTOM_URL}?{urlencode(params)}", static_id


def build_simbrief_edit_url(static_id: str | None = None) -> str:
    """Build SimBrief's direct browser edit URL for the last or static-ID-tracked flight."""
    params: dict[str, str] = {"editflight": "last"}
    if static_id and static_id.strip():
        params["static_id"] = static_id.strip()
    return f"{SIMBRIEF_DISPATCH_EDIT_URL}?{urlencode(params)}"


class SimBriefClient:
    """Async HTTP client for fetching SimBrief OFPs and downloading OFP files."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float | None = None,
    ) -> None:
        self._transport = transport
        self._timeout = timeout if timeout is not None else get_http_timeout()

    def _make_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            headers={"User-Agent": HTTP_USER_AGENT},
            timeout=self._timeout,
            transport=self._transport,
            follow_redirects=True,
        )

    async def fetch_ofp(
        self,
        simbrief_id: str,
        *,
        static_id: str | None = None,
    ) -> tuple[SimBriefOFP, dict[str, Any]]:
        """Fetch an Operational Flight Plan from `xml.fetcher.php?json=1`.

        Automatically detects numeric Pilot ID (`userid=`) vs username (`username=`).
        Returns ``(parsed_ofp, raw_json_payload)``.
        """
        cleaned_id = simbrief_id.strip()
        if not cleaned_id:
            raise SimBriefError(
                "No SimBrief Pilot ID or username provided. Set SIMBRIEF_USER_ID in `.env` "
                "or tell the agent your SimBrief Pilot ID."
            )

        params: dict[str, str] = {"json": "1"}
        id_type = "userid" if cleaned_id.isdigit() else "username"
        params[id_type] = cleaned_id

        if static_id and static_id.strip():
            params["static_id"] = static_id.strip()

        pilot_hash = pseudonymize_identifier(cleaned_id)
        with start_custom_span(
            "flight_planner.simbrief.fetch_ofp",
            attributes={
                "simbrief.id_type": id_type,
                "simbrief.pilot_ref": pilot_hash,
                "simbrief.has_static_id": bool(static_id and static_id.strip()),
            },
        ) as span:
            async with self._make_client() as client:
                response = await client.get(SIMBRIEF_FETCH_URL, params=params)
                span.set_attribute("http.status_code", response.status_code)
                if response.status_code >= 400:
                    # SimBrief sometimes returns HTTP 400 with a JSON `fetch.status` message.
                    try:
                        err_json = response.json()
                        err_msg = _as_str(err_json.get("fetch", {}).get("status"))
                        if err_msg:
                            raise SimBriefError(f"SimBrief API error: {err_msg}")
                    except ValueError:
                        pass
                    raise SimBriefError(
                        f"SimBrief request failed with HTTP {response.status_code}."
                    )

                try:
                    payload = response.json()
                except ValueError as exc:
                    raise SimBriefError("SimBrief returned non-JSON content.") from exc

            if not isinstance(payload, dict):
                raise SimBriefError("Unexpected SimBrief response format.")

            ofp = parse_simbrief_ofp(payload, simbrief_user_id=cleaned_id)
            set_safe_span_attributes(
                span,
                {
                    "ofp.origin": ofp.origin.icao_code,
                    "ofp.destination": ofp.destination.icao_code,
                    "ofp.aircraft": ofp.aircraft_icao,
                    "ofp.flight_rules": ofp.flight_rules,
                },
            )
            log_event(
                logger,
                logging.INFO,
                "simbrief.fetch_ofp",
                "Fetched SimBrief OFP.",
                span=span,
                pilot_ref=pilot_hash,
                origin=ofp.origin.icao_code,
                destination=ofp.destination.icao_code,
                aircraft=ofp.aircraft_icao,
                static_id=ofp.static_id,
            )
            return ofp, payload

    async def download_binary(self, url: str) -> bytes:
        """Download a binary file (PDF or MSFS `.pln`) from SimBrief."""
        if not url.startswith(("http://", "https://")):
            raise SimBriefError(f"Invalid download URL: {url}")
        with start_custom_span(
            "flight_planner.simbrief.download_artifact",
            attributes={"simbrief.artifact_url": url},
        ) as span:
            async with self._make_client() as client:
                response = await client.get(url)
                span.set_attribute("http.status_code", response.status_code)
                if response.status_code >= 400:
                    raise SimBriefError(
                        f"Failed to download artifact from SimBrief (HTTP {response.status_code})."
                    )
                span.set_attribute("artifact.bytes", len(response.content))
                log_event(
                    logger,
                    logging.INFO,
                    "simbrief.download_artifact",
                    "Downloaded binary artifact from SimBrief.",
                    span=span,
                    bytes_downloaded=len(response.content),
                    http_status=response.status_code,
                )
                return response.content
