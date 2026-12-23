"""Async HTTP client for NOAA Aviation Weather Center, FAA D-ATIS, and VATSIM ATIS.

All three data sources are completely free and require no API keys:
- NOAA Aviation Weather Center: https://aviationweather.gov/api/data/{metar,taf,pirep,airsigmet,airport}
- FAA Digital ATIS (US major airports): https://datis.clowd.io/api/{ICAO}
- VATSIM Network ATIS (global when ATC online): https://data.vatsim.net/v3/afv-atis-data.json
"""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from ..config import (
    AWC_BASE_URL,
    DATIS_BASE_URL,
    HTTP_USER_AGENT,
    SIM_ONLY_DISCLAIMER,
    VATSIM_ATIS_URL,
    get_http_timeout,
)
from ..models import (
    AtisBroadcast,
    CloudLayer,
    MetarReport,
    TafPeriod,
    TafReport,
    normalize_icao,
)
from ..observability.logging import log_event
from ..observability.tracing import set_safe_span_attributes, start_custom_span
from ..planning import (
    classify_flight_category,
    compute_ceiling_ft,
    evaluate_faa_123_rule,
    evaluate_vfr_feasibility,
    recommend_runway_from_wind,
)

logger = logging.getLogger("flight_planner.services.weather_client")


def _parse_visibility_sm(raw: Any) -> float | None:
    """Parse NOAA visibility representations such as 10, '10+', '6+', '1/2', or '1 1/2'."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return float(raw)

    text = str(raw).strip().rstrip("+").upper().replace("SM", "").strip()
    if not text:
        return None
    # Handle European/ICAO metric 9999 (~6.2+ SM)
    if text == "9999":
        return 10.0
    try:
        return float(text)
    except ValueError:
        pass

    # Handle mixed or simple fractions like "1 1/2" or "3/4"
    parts = text.split()
    total = 0.0
    for part in parts:
        if "/" in part:
            num_s, den_s = part.split("/", 1)
            try:
                num, den = float(num_s), float(den_s)
                if den != 0:
                    total += num / den
            except ValueError:
                return None
        else:
            try:
                total += float(part)
            except ValueError:
                return None
    return total if total > 0 else None


def _parse_clouds(raw_clouds: Any) -> list[CloudLayer]:
    """Parse NOAA `clouds` array into typed `CloudLayer` objects."""
    if not isinstance(raw_clouds, list):
        return []
    layers: list[CloudLayer] = []
    for item in raw_clouds:
        if not isinstance(item, dict):
            continue
        cover = str(item.get("cover") or "").strip().upper()
        if not cover:
            continue
        base_raw = item.get("base")
        base_ft: int | None = None
        if base_raw is not None and base_raw != "":
            try:
                base_ft = int(float(base_raw))
            except (TypeError, ValueError):
                base_ft = None
        cloud_type = item.get("type")
        layers.append(
            CloudLayer(
                cover=cover,
                base_ft_agl=base_ft,
                cloud_type=str(cloud_type) if cloud_type else None,
            )
        )
    return layers


def _safe_int(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, (dict, list)):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _safe_float(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, (dict, list)):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_altimeter_from_metar(raw_metar: str) -> str | None:
    """Extract altimeter token (e.g. 'A3012' or 'Q1013') from a raw METAR string."""
    match = re.search(r"\b([AQ]\d{4})\b", raw_metar.upper())
    return match.group(1) if match else None


def _extract_wind_from_metar(raw_metar: str) -> str | None:
    """Extract surface wind group (e.g. '24012G18KT' or 'VRB03KT') from a raw METAR."""
    match = re.search(r"\b((?:\d{3}|VRB)\d{2,3}(?:G\d{2,3})?KT)\b", raw_metar.upper())
    return match.group(1) if match else None


class AviationWeatherClient:
    """Async client for live METAR, TAF, PIREP, SIGMET, Airport, FAA D-ATIS, and VATSIM ATIS."""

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
            headers={"User-Agent": HTTP_USER_AGENT, "Accept": "application/json"},
            timeout=self._timeout,
            transport=self._transport,
            follow_redirects=True,
        )

    async def _get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        """Execute an HTTP GET request and safely parse JSON, handling HTTP 204."""
        async with self._make_client() as client:
            response = await client.get(url, params=params)
            if response.status_code == 204 or not response.content:
                return []
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()

    async def get_metar(self, icao_codes: list[str]) -> list[MetarReport]:
        """Fetch live METAR observations from NOAA Aviation Weather Center."""
        normalized = [normalize_icao(code) for code in icao_codes if code.strip()]
        if not normalized:
            return []

        with start_custom_span(
            "flight_planner.weather.get_metar",
            attributes={"weather.icaos": normalized},
        ) as span:
            payload = await self._get_json(
                f"{AWC_BASE_URL}/metar",
                params={"ids": ",".join(normalized), "format": "json"},
            )
            if not isinstance(payload, list):
                span.set_attribute("weather.metar_count", 0)
                return []

            reports: list[MetarReport] = []
            for item in payload:
                if not isinstance(item, dict):
                    continue
                icao = str(item.get("icaoId") or item.get("stationId") or "").upper()
                raw_text = str(item.get("rawOb") or item.get("raw_text") or "").strip()
                clouds = _parse_clouds(item.get("clouds"))
                ceiling_ft = compute_ceiling_ft(clouds)
                vis_raw = str(item.get("visib") or "")
                vis_sm = _parse_visibility_sm(item.get("visib"))

                # NOAA AWC API returns `altim` in hPa (millibars, e.g. 1018.3) or inHg (e.g. 30.12).
                altim_val = _safe_float(item.get("altim"))
                altim_inhg: float | None = None
                if altim_val is not None:
                    altim_inhg = round(altim_val * 0.02953, 2) if altim_val > 100 else round(altim_val, 2)

                wdir_raw = item.get("wdir")
                wdir: int | str | None
                if isinstance(wdir_raw, str) and wdir_raw.upper() == "VRB":
                    wdir = "VRB"
                else:
                    wdir = _safe_int(wdir_raw)

                flt_cat = str(
                    item.get("fltCat") or item.get("flightCategory") or ""
                ).strip().upper()
                if not flt_cat:
                    flt_cat = classify_flight_category(ceiling_ft, vis_sm)

                reports.append(
                    MetarReport(
                        icao=icao,
                        raw_text=raw_text,
                        observation_time=str(item.get("reportTime") or item.get("obsTime") or ""),
                        flight_category=flt_cat,
                        temp_c=_safe_float(item.get("temp")),
                        dewpoint_c=_safe_float(item.get("dewp")),
                        wind_dir_deg=wdir,
                        wind_speed_kt=_safe_int(item.get("wspd")),
                        wind_gust_kt=_safe_int(item.get("wgst")),
                        visibility_sm=vis_sm,
                        visibility_raw=vis_raw,
                        altimeter_inhg=altim_inhg,
                        ceiling_ft_agl=ceiling_ft,
                        clouds=clouds,
                        wx_string=str(item.get("wxString") or ""),
                    )
                )
            span.set_attribute("weather.metar_count", len(reports))
            return reports

    async def get_taf(self, icao_codes: list[str]) -> list[TafReport]:
        """Fetch live TAF terminal forecasts from NOAA Aviation Weather Center."""
        normalized = [normalize_icao(code) for code in icao_codes if code.strip()]
        if not normalized:
            return []

        payload = await self._get_json(
            f"{AWC_BASE_URL}/taf",
            params={"ids": ",".join(normalized), "format": "json"},
        )
        if not isinstance(payload, list):
            return []

        reports: list[TafReport] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            periods: list[TafPeriod] = []
            for fcst in item.get("fcsts") or []:
                if not isinstance(fcst, dict):
                    continue
                clouds = _parse_clouds(fcst.get("clouds"))
                wdir_raw = fcst.get("wdir")
                wdir: int | str | None = (
                    "VRB"
                    if isinstance(wdir_raw, str) and wdir_raw.upper() == "VRB"
                    else _safe_int(wdir_raw)
                )
                periods.append(
                    TafPeriod(
                        change_indicator=str(fcst.get("fcstChange") or "BASE"),
                        time_from=_safe_int(fcst.get("timeFrom")),
                        time_to=_safe_int(fcst.get("timeTo")),
                        probability=_safe_int(fcst.get("probability")),
                        wind_dir_deg=wdir,
                        wind_speed_kt=_safe_int(fcst.get("wspd")),
                        wind_gust_kt=_safe_int(fcst.get("wgst")),
                        visibility_sm=_parse_visibility_sm(fcst.get("visib")),
                        ceiling_ft_agl=compute_ceiling_ft(clouds),
                        wx_string=str(fcst.get("wxString") or ""),
                        clouds=clouds,
                    )
                )
            reports.append(
                TafReport(
                    icao=str(item.get("icaoId") or "").upper(),
                    raw_text=str(item.get("rawTAF") or "").strip(),
                    issue_time=str(item.get("issueTime") or ""),
                    valid_from=_safe_int(item.get("validTimeFrom")),
                    valid_to=_safe_int(item.get("validTimeTo")),
                    periods=periods,
                )
            )
        return reports

    async def get_airport_info(self, icao_code: str) -> dict[str, Any] | None:
        """Fetch airport metadata (name, elevation, coordinates, runways) from NOAA AWC."""
        icao = normalize_icao(icao_code)
        payload = await self._get_json(
            f"{AWC_BASE_URL}/airport",
            params={"ids": icao, "format": "json"},
        )
        if not isinstance(payload, list) or not payload:
            return None
        info = payload[0]
        if not isinstance(info, dict):
            return None

        # Extract individual runway ends from strings like "09L/27R"
        runway_ends: list[str] = []
        for rwy in info.get("runways") or []:
            if isinstance(rwy, dict):
                rwy_id = str(rwy.get("id") or "")
                for end in rwy_id.split("/"):
                    cleaned = end.strip().upper()
                    if cleaned:
                        runway_ends.append(cleaned)

        return {
            "icao": str(info.get("icaoId") or icao).upper(),
            "name": str(info.get("name") or ""),
            "state": str(info.get("state") or ""),
            "country": str(info.get("country") or ""),
            "elevation_ft": _safe_int(info.get("elev")),
            "lat": _safe_float(info.get("lat")),
            "lon": _safe_float(info.get("lon")),
            "runway_ends": runway_ends,
            "runways_raw": info.get("runways") or [],
        }

    async def get_pireps(self, icao_code: str, distance_nm: int = 100) -> list[dict[str, Any]]:
        """Fetch recent pilot reports (PIREPs) near an airport from NOAA AWC."""
        icao = normalize_icao(icao_code)
        safe_dist = max(10, min(distance_nm, 400))
        payload = await self._get_json(
            f"{AWC_BASE_URL}/pirep",
            params={"id": icao, "distance": safe_dist, "format": "json"},
        )
        if not isinstance(payload, list):
            return []
        results: list[dict[str, Any]] = []
        for item in payload[:10]:
            if isinstance(item, dict):
                results.append(
                    {
                        "raw": str(item.get("rawOb") or item.get("raw") or ""),
                        "aircraft": str(item.get("acType") or ""),
                        "flight_level": item.get("fltlvl"),
                        "turbulence": item.get("tbInt1") or item.get("turb"),
                        "icing": item.get("icgInt1") or item.get("icing"),
                        "obs_time": item.get("obsTime"),
                    }
                )
        return results

    async def get_sigmets(self) -> list[dict[str, Any]]:
        """Fetch active US AIRMETs/SIGMETs from NOAA AWC."""
        try:
            payload = await self._get_json(
                f"{AWC_BASE_URL}/airsigmet",
                params={"format": "json"},
            )
        except httpx.HTTPError as exc:
            log_event(
                logger,
                logging.WARNING,
                "weather.sigmet_fetch_error",
                "Failed to fetch SIGMETs from NOAA AWC.",
                error=str(exc),
            )
            return []
        if not isinstance(payload, list):
            return []
        return [
            {
                "hazard": str(item.get("hazard") or ""),
                "severity": str(item.get("severity") or ""),
                "type": str(item.get("airSigmetType") or ""),
                "altitude_low_ft": item.get("altitudeLow1"),
                "altitude_hi_ft": item.get("altitudeHi1"),
                "raw": str(item.get("rawAirSigmet") or ""),
            }
            for item in payload[:15]
            if isinstance(item, dict)
        ]

    async def get_datis(self, icao_code: str) -> list[AtisBroadcast]:
        """Fetch real-world FAA D-ATIS from datis.clowd.io (US major airports)."""
        icao = normalize_icao(icao_code)
        try:
            payload = await self._get_json(f"{DATIS_BASE_URL}/{icao}")
        except httpx.HTTPError as exc:
            log_event(
                logger,
                logging.DEBUG,
                "weather.datis_unavailable",
                f"FAA D-ATIS unavailable for {icao}.",
                icao=icao,
                error=str(exc),
            )
            return []

        if not isinstance(payload, list):
            return []

        broadcasts: list[AtisBroadcast] = []
        for entry in payload:
            if not isinstance(entry, dict) or not entry.get("datis"):
                continue
            broadcasts.append(
                AtisBroadcast(
                    icao=str(entry.get("airport") or icao).upper(),
                    source="faa_datis",
                    broadcast_type=str(entry.get("type") or "combined").lower(),
                    atis_code=str(entry.get("code") or entry.get("letter") or "").upper(),
                    text=str(entry.get("datis") or "").strip(),
                )
            )
        return broadcasts

    async def get_vatsim_atis(self, icao_code: str) -> list[AtisBroadcast]:
        """Fetch active VATSIM ATIS broadcasts matching the airport ICAO."""
        icao = normalize_icao(icao_code)
        try:
            payload = await self._get_json(VATSIM_ATIS_URL)
        except httpx.HTTPError as exc:
            log_event(
                logger,
                logging.DEBUG,
                "weather.vatsim_unavailable",
                "VATSIM ATIS feed unavailable.",
                icao=icao,
                error=str(exc),
            )
            return []

        if not isinstance(payload, list):
            return []

        prefix = f"{icao}_"
        broadcasts: list[AtisBroadcast] = []
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            callsign = str(entry.get("callsign") or "").upper()
            if not (callsign == icao or callsign.startswith(prefix)):
                continue
            text_lines = entry.get("text_atis")
            if isinstance(text_lines, list):
                text = " ".join(str(line).strip() for line in text_lines if line)
            else:
                text = str(text_lines or "").strip()

            b_type = "combined"
            if "_A_" in callsign or "ARR" in callsign:
                b_type = "arrival"
            elif "_D_" in callsign or "DEP" in callsign:
                b_type = "departure"

            broadcasts.append(
                AtisBroadcast(
                    icao=icao,
                    source="vatsim_atis",
                    broadcast_type=b_type,
                    atis_code=str(entry.get("atis_code") or "").upper(),
                    callsign=callsign,
                    frequency=str(entry.get("frequency") or ""),
                    text=text,
                )
            )
        return broadcasts

    async def get_best_atis(self, icao_code: str) -> list[AtisBroadcast]:
        """Fetch live ATIS with graceful fallback: FAA D-ATIS -> VATSIM ATIS -> NOAA METAR.

        Implements the geographic fallback strategy from `idea.md`:
        `datis.clowd.io` covers major US FAA D-ATIS fields; international or smaller
        GA airports automatically fall back to VATSIM ATIS (if staffed) or live METAR.
        """
        icao = normalize_icao(icao_code)

        with start_custom_span(
            "flight_planner.weather.get_atis",
            attributes={"weather.icao": icao},
        ) as span:
            datis = await self.get_datis(icao)
            if datis:
                span.set_attribute("atis.resolved_source", "faa_datis")
                log_event(
                    logger,
                    logging.INFO,
                    "weather.atis_resolved",
                    f"Resolved FAA D-ATIS for {icao}.",
                    span=span,
                    icao=icao,
                    source="faa_datis",
                )
                return datis

            vatsim = await self.get_vatsim_atis(icao)
            if vatsim:
                span.set_attribute("atis.resolved_source", "vatsim_atis")
                log_event(
                    logger,
                    logging.INFO,
                    "weather.atis_resolved",
                    f"Resolved VATSIM ATIS for {icao}.",
                    span=span,
                    icao=icao,
                    source="vatsim_atis",
                )
                return vatsim

            metars = await self.get_metar([icao])
            if metars:
                m = metars[0]
                span.set_attribute("atis.resolved_source", "metar_fallback")
                log_event(
                    logger,
                    logging.INFO,
                    "weather.atis_resolved",
                    f"Fell back to NOAA METAR for {icao} ATIS.",
                    span=span,
                    icao=icao,
                    source="metar_fallback",
                )
                return [
                    AtisBroadcast(
                        icao=icao,
                        source="metar_fallback",
                        broadcast_type="metar",
                        text=m.raw_text,
                        note=(
                            f"No FAA D-ATIS or active VATSIM ATIS available for {icao}; "
                            "falling back to live NOAA METAR observation."
                        ),
                    )
                ]

            span.set_attribute("atis.resolved_source", "none")
            return []

    async def cross_check_simbrief_weather(
        self,
        icao_code: str,
        simbrief_metar: str = "",
    ) -> dict[str, Any]:
        """Compare SimBrief's bundled METAR against live NOAA METAR and live ATIS."""
        icao = normalize_icao(icao_code)
        live_metars = await self.get_metar([icao])
        live_atis = await self.get_best_atis(icao)
        live_metar = live_metars[0] if live_metars else None

        discrepancies: list[str] = []
        sb_clean = " ".join(simbrief_metar.split()).upper()

        if sb_clean and live_metar:
            live_clean = " ".join(live_metar.raw_text.split()).upper()
            if sb_clean != live_clean:
                sb_altim = _extract_altimeter_from_metar(sb_clean)
                live_altim = _extract_altimeter_from_metar(live_clean)
                if sb_altim and live_altim and sb_altim != live_altim:
                    discrepancies.append(
                        f"Altimeter changed: SimBrief had {sb_altim}, live METAR has {live_altim}."
                    )
                sb_wind = _extract_wind_from_metar(sb_clean)
                live_wind = _extract_wind_from_metar(live_clean)
                if sb_wind and live_wind and sb_wind != live_wind:
                    discrepancies.append(
                        f"Surface winds changed: SimBrief had {sb_wind}, live METAR has {live_wind}."
                    )
                if not discrepancies:
                    discrepancies.append(
                        "Live METAR observation has updated since SimBrief generated the OFP."
                    )

        return {
            "icao": icao,
            "simbrief_metar": simbrief_metar or None,
            "live_metar": live_metar.model_dump() if live_metar else None,
            "live_atis": [a.model_dump() for a in live_atis],
            "matches_live": bool(sb_clean and live_metar and not discrepancies),
            "discrepancies": discrepancies,
            "disclaimer": SIM_ONLY_DISCLAIMER,
        }

    async def evaluate_flight_weather(
        self,
        *,
        origin_icao: str,
        destination_icao: str,
        flight_rules: str = "IFR",
        simbrief_orig_metar: str = "",
        simbrief_dest_metar: str = "",
    ) -> dict[str, Any]:
        """Full pre-flight weather & ATIS evaluation for origin and destination."""
        orig = normalize_icao(origin_icao)
        dest = normalize_icao(destination_icao)
        rules = "VFR" if flight_rules.strip().upper() == "VFR" else "IFR"

        with start_custom_span(
            "flight_planner.weather.evaluate_flight",
            attributes={
                "flight.origin": orig,
                "flight.destination": dest,
                "flight.rules": rules,
            },
        ) as span:
            metars = await self.get_metar([orig, dest])
            tafs = await self.get_taf([orig, dest])
            metar_map = {m.icao: m for m in metars}
            taf_map = {t.icao: t for t in tafs}

            orig_metar = metar_map.get(orig)
            dest_metar = metar_map.get(dest)
            orig_taf = taf_map.get(orig)
            dest_taf = taf_map.get(dest)

            orig_atis = await self.get_best_atis(orig)
            dest_atis = await self.get_best_atis(dest)

            orig_airport = await self.get_airport_info(orig)
            dest_airport = await self.get_airport_info(dest)

            orig_rwy_rec = recommend_runway_from_wind(
                orig_airport["runway_ends"] if orig_airport else [],
                orig_metar.wind_dir_deg if orig_metar else None,
                orig_metar.wind_speed_kt if orig_metar else None,
            )
            dest_rwy_rec = recommend_runway_from_wind(
                dest_airport["runway_ends"] if dest_airport else [],
                dest_metar.wind_dir_deg if dest_metar else None,
                dest_metar.wind_speed_kt if dest_metar else None,
            )

            altn_required, altn_reason = evaluate_faa_123_rule(dest_metar, dest_taf)
            vfr_eval = evaluate_vfr_feasibility(orig_metar, dest_metar)

            simbrief_cross_check: dict[str, Any] = {}
            if simbrief_orig_metar:
                simbrief_cross_check["origin"] = await self.cross_check_simbrief_weather(
                    orig, simbrief_orig_metar
                )
            if simbrief_dest_metar:
                simbrief_cross_check["destination"] = await self.cross_check_simbrief_weather(
                    dest, simbrief_dest_metar
                )

            set_safe_span_attributes(
                span,
                {
                    "weather.vfr_status": str(vfr_eval.get("status", "")),
                    "weather.alternate_required": altn_required,
                },
            )
            return {
                "origin": {
                    "icao": orig,
                    "metar": orig_metar.model_dump() if orig_metar else None,
                    "taf": orig_taf.model_dump() if orig_taf else None,
                    "atis": [a.model_dump() for a in orig_atis],
                    "runway_recommendation": orig_rwy_rec,
                },
                "destination": {
                    "icao": dest,
                    "metar": dest_metar.model_dump() if dest_metar else None,
                    "taf": dest_taf.model_dump() if dest_taf else None,
                    "atis": [a.model_dump() for a in dest_atis],
                    "runway_recommendation": dest_rwy_rec,
                },
                "requested_flight_rules": rules,
                "vfr_evaluation": vfr_eval,
                "ifr_alternate_evaluation": {
                    "alternate_required": altn_required,
                    "reason": altn_reason,
                },
                "simbrief_cross_check": simbrief_cross_check,
                "disclaimer": SIM_ONLY_DISCLAIMER,
            }
