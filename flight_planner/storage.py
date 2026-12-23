"""Lightweight SQLite history store for SimBrief flights.

Why this exists (teaching note from `idea.md`):
    SimBrief's public `xml.fetcher.php` endpoint only returns a pilot's *latest*
    OFP (or a single specific plan when queried with `&static_id=...`). Listing
    account-wide flight history requires Navigraph OAuth2 + developer approval.
    Maintaining a local SQLite flight log lets our ADK agent track every flight
    created or fetched—including its `static_id`, `ofp_id`, pre-filled dispatch
    URL, and cached OFP JSON snapshot—with zero external credentials.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import SimBriefOFP, TrackedFlight


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FlightHistoryStore:
    """Thread-safe local SQLite store for tracked SimBrief flight plans."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tracked_flights (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    simbrief_user_id TEXT NOT NULL,
                    static_id TEXT NOT NULL DEFAULT '',
                    ofp_id TEXT NOT NULL DEFAULT '',
                    origin TEXT NOT NULL DEFAULT '',
                    destination TEXT NOT NULL DEFAULT '',
                    alternate TEXT NOT NULL DEFAULT '',
                    aircraft_icao TEXT NOT NULL DEFAULT '',
                    flight_rules TEXT NOT NULL DEFAULT 'I',
                    route TEXT NOT NULL DEFAULT '',
                    initial_altitude TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'fetched',
                    dispatch_url TEXT NOT NULL DEFAULT '',
                    ofp_json TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_tracked_flights_static_id
                ON tracked_flights (static_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_tracked_flights_ofp_id
                ON tracked_flights (ofp_id)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pilot_memory_profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    memory_key TEXT NOT NULL,
                    memory_value TEXT NOT NULL,
                    source_session_id TEXT NOT NULL DEFAULT '',
                    occurrences INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (user_id, category, memory_key)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pilot_memory_user
                ON pilot_memory_profiles (user_id, updated_at DESC)
                """
            )

    def record_draft(
        self,
        *,
        simbrief_user_id: str,
        static_id: str,
        origin: str,
        destination: str,
        alternate: str = "",
        aircraft_icao: str = "",
        flight_rules: str = "I",
        route: str = "",
        initial_altitude: str = "",
        dispatch_url: str = "",
    ) -> TrackedFlight:
        """Insert or update a pending draft flight before the user clicks Generate."""
        now = _utc_now_iso()
        with self._connect() as conn:
            existing = None
            if static_id:
                existing = conn.execute(
                    "SELECT id, created_at FROM tracked_flights WHERE static_id = ? LIMIT 1",
                    (static_id,),
                ).fetchone()

            if existing:
                conn.execute(
                    """
                    UPDATE tracked_flights
                    SET simbrief_user_id = ?, origin = ?, destination = ?, alternate = ?,
                        aircraft_icao = ?, flight_rules = ?, route = ?, initial_altitude = ?,
                        status = 'draft_url_created', dispatch_url = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        simbrief_user_id,
                        origin,
                        destination,
                        alternate,
                        aircraft_icao,
                        flight_rules,
                        route,
                        initial_altitude,
                        dispatch_url,
                        now,
                        existing["id"],
                    ),
                )
                row_id = int(existing["id"])
                created_at = str(existing["created_at"])
            else:
                cursor = conn.execute(
                    """
                    INSERT INTO tracked_flights (
                        simbrief_user_id, static_id, ofp_id, origin, destination,
                        alternate, aircraft_icao, flight_rules, route, initial_altitude,
                        status, dispatch_url, ofp_json, created_at, updated_at
                    ) VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?, 'draft_url_created', ?, '', ?, ?)
                    """,
                    (
                        simbrief_user_id,
                        static_id,
                        origin,
                        destination,
                        alternate,
                        aircraft_icao,
                        flight_rules,
                        route,
                        initial_altitude,
                        dispatch_url,
                        now,
                        now,
                    ),
                )
                row_id = int(cursor.lastrowid or 0)
                created_at = now

        return TrackedFlight(
            id=row_id,
            simbrief_user_id=simbrief_user_id,
            static_id=static_id,
            ofp_id="",
            origin=origin,
            destination=destination,
            alternate=alternate,
            aircraft_icao=aircraft_icao,
            flight_rules=flight_rules,
            route=route,
            initial_altitude=initial_altitude,
            status="draft_url_created",
            dispatch_url=dispatch_url,
            created_at=created_at,
            updated_at=now,
        )

    def record_fetched_ofp(
        self,
        ofp: SimBriefOFP,
        *,
        raw_payload: dict[str, Any] | None = None,
    ) -> TrackedFlight:
        """Upsert a fetched SimBrief OFP into local history."""
        now = _utc_now_iso()
        alternate_str = ",".join(a.icao_code for a in ofp.alternates if a.icao_code)
        alt_str = str(ofp.initial_altitude_ft) if ofp.initial_altitude_ft else ""
        ofp_json_str = json.dumps(
            raw_payload if raw_payload is not None else ofp.model_dump()
        )

        with self._connect() as conn:
            existing = None
            if ofp.static_id:
                existing = conn.execute(
                    "SELECT id, created_at, dispatch_url FROM tracked_flights WHERE static_id = ? LIMIT 1",
                    (ofp.static_id,),
                ).fetchone()
            if existing is None and ofp.ofp_id:
                existing = conn.execute(
                    "SELECT id, created_at, dispatch_url FROM tracked_flights WHERE ofp_id = ? LIMIT 1",
                    (ofp.ofp_id,),
                ).fetchone()

            if existing:
                conn.execute(
                    """
                    UPDATE tracked_flights
                    SET simbrief_user_id = ?, static_id = ?, ofp_id = ?, origin = ?,
                        destination = ?, alternate = ?, aircraft_icao = ?, flight_rules = ?,
                        route = ?, initial_altitude = ?, status = 'fetched',
                        ofp_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        ofp.simbrief_user_id,
                        ofp.static_id,
                        ofp.ofp_id,
                        ofp.origin.icao_code,
                        ofp.destination.icao_code,
                        alternate_str,
                        ofp.aircraft_icao,
                        ofp.flight_rules,
                        ofp.route,
                        alt_str,
                        ofp_json_str,
                        now,
                        existing["id"],
                    ),
                )
                row_id = int(existing["id"])
                created_at = str(existing["created_at"])
                dispatch_url = str(existing["dispatch_url"])
            else:
                cursor = conn.execute(
                    """
                    INSERT INTO tracked_flights (
                        simbrief_user_id, static_id, ofp_id, origin, destination,
                        alternate, aircraft_icao, flight_rules, route, initial_altitude,
                        status, dispatch_url, ofp_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'fetched', '', ?, ?, ?)
                    """,
                    (
                        ofp.simbrief_user_id,
                        ofp.static_id,
                        ofp.ofp_id,
                        ofp.origin.icao_code,
                        ofp.destination.icao_code,
                        alternate_str,
                        ofp.aircraft_icao,
                        ofp.flight_rules,
                        ofp.route,
                        alt_str,
                        ofp_json_str,
                        now,
                        now,
                    ),
                )
                row_id = int(cursor.lastrowid or 0)
                created_at = now
                dispatch_url = ""

        return TrackedFlight(
            id=row_id,
            simbrief_user_id=ofp.simbrief_user_id,
            static_id=ofp.static_id,
            ofp_id=ofp.ofp_id,
            origin=ofp.origin.icao_code,
            destination=ofp.destination.icao_code,
            alternate=alternate_str,
            aircraft_icao=ofp.aircraft_icao,
            flight_rules=ofp.flight_rules,
            route=ofp.route,
            initial_altitude=alt_str,
            status="fetched",
            dispatch_url=dispatch_url,
            created_at=created_at,
            updated_at=now,
        )

    def list_flights(
        self,
        *,
        simbrief_user_id: str | None = None,
        limit: int = 20,
    ) -> list[TrackedFlight]:
        """Return recent tracked flights ordered by most recently updated."""
        safe_limit = max(1, min(limit, 100))
        with self._connect() as conn:
            if simbrief_user_id:
                rows = conn.execute(
                    """
                    SELECT * FROM tracked_flights
                    WHERE simbrief_user_id = ?
                    ORDER BY updated_at DESC, id DESC
                    LIMIT ?
                    """,
                    (simbrief_user_id, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM tracked_flights
                    ORDER BY updated_at DESC, id DESC
                    LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()
        return [self._row_to_model(row) for row in rows]

    def get_by_static_id(self, static_id: str) -> TrackedFlight | None:
        """Look up a tracked flight by its SimBrief `static_id`."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tracked_flights WHERE static_id = ? ORDER BY updated_at DESC LIMIT 1",
                (static_id,),
            ).fetchone()
        return self._row_to_model(row) if row else None

    def get_cached_ofp_payload(self, identifier: str) -> dict[str, Any] | None:
        """Retrieve cached OFP JSON by `static_id` or `ofp_id`."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT ofp_json FROM tracked_flights
                WHERE (static_id = ? OR ofp_id = ?) AND ofp_json != ''
                ORDER BY updated_at DESC LIMIT 1
                """,
                (identifier, identifier),
            ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["ofp_json"])
        except json.JSONDecodeError:
            return None

    def upsert_pilot_memory(
        self,
        *,
        user_id: str,
        category: str,
        memory_key: str,
        memory_value: str,
        source_session_id: str = "",
    ) -> dict[str, Any]:
        """Insert or update a consolidated long-term pilot preference/fact in SQLite."""
        now = _utc_now_iso()
        clean_user = user_id.strip() or "default_pilot"
        clean_cat = category.strip().lower()
        clean_key = memory_key.strip().lower()
        clean_val = memory_value.strip()

        with self._connect() as conn:
            existing = conn.execute(
                """
                SELECT id, occurrences, created_at FROM pilot_memory_profiles
                WHERE user_id = ? AND category = ? AND memory_key = ?
                LIMIT 1
                """,
                (clean_user, clean_cat, clean_key),
            ).fetchone()

            if existing:
                new_occ = int(existing["occurrences"]) + 1
                conn.execute(
                    """
                    UPDATE pilot_memory_profiles
                    SET memory_value = ?, source_session_id = ?, occurrences = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (clean_val, source_session_id, new_occ, now, existing["id"]),
                )
                created_at = str(existing["created_at"])
            else:
                new_occ = 1
                conn.execute(
                    """
                    INSERT INTO pilot_memory_profiles (
                        user_id, category, memory_key, memory_value,
                        source_session_id, occurrences, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (clean_user, clean_cat, clean_key, clean_val, source_session_id, now, now),
                )
                created_at = now

        return {
            "user_id": clean_user,
            "category": clean_cat,
            "memory_key": clean_key,
            "memory_value": clean_val,
            "occurrences": new_occ,
            "source_session_id": source_session_id,
            "created_at": created_at,
            "updated_at": now,
        }

    def list_pilot_memories(
        self,
        *,
        user_id: str,
        category: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return consolidated long-term memories for a pilot ordered by recency."""
        safe_limit = max(1, min(limit, 200))
        with self._connect() as conn:
            if category:
                rows = conn.execute(
                    """
                    SELECT user_id, category, memory_key, memory_value,
                           source_session_id, occurrences, created_at, updated_at
                    FROM pilot_memory_profiles
                    WHERE user_id = ? AND category = ?
                    ORDER BY occurrences DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (user_id.strip(), category.strip().lower(), safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT user_id, category, memory_key, memory_value,
                           source_session_id, occurrences, created_at, updated_at
                    FROM pilot_memory_profiles
                    WHERE user_id = ?
                    ORDER BY occurrences DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (user_id.strip(), safe_limit),
                ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> TrackedFlight:
        return TrackedFlight(
            id=int(row["id"]),
            simbrief_user_id=str(row["simbrief_user_id"]),
            static_id=str(row["static_id"]),
            ofp_id=str(row["ofp_id"]),
            origin=str(row["origin"]),
            destination=str(row["destination"]),
            alternate=str(row["alternate"]),
            aircraft_icao=str(row["aircraft_icao"]),
            flight_rules=str(row["flight_rules"]),
            route=str(row["route"]),
            initial_altitude=str(row["initial_altitude"]),
            status="draft_url_created"
            if row["status"] == "draft_url_created"
            else "fetched",
            dispatch_url=str(row["dispatch_url"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )
