"""Background / async memory consolidation plugin for Google ADK.

Teaching highlights:
1. **Non-blocking background consolidation (`asyncio.create_task`)**:
   In `after_run_callback`, instead of delaying the user's response waiting for
   memory indexing/database writes, this plugin schedules an async background task
   tracked in `self._pending_tasks` (preventing garbage collection of in-flight tasks).
2. **Dual Long-Term Memory Persistence**:
   - **ADK Memory Service / Memory Bank**: Pushes PII-scrubbed session events into
     `invocation_context.memory_service` (`InMemoryMemoryService`, `SqliteMemoryService`,
     or `VertexAiMemoryBankService`) so future sessions recall past flights via
     `preload_memory` and `load_memory`.
   - **Structured SQLite Pilot Profile**: Consolidates durable pilot preferences
     (favorite aircraft, frequent airports, IFR/VFR preference, weight units, active
     route) into `pilot_memory_profiles` inside `FlightHistoryStore`.
3. **Graceful Async Shutdown (`close()` / `drain()`)**:
   Overrides `BasePlugin.close()` so `await runner.close()` cleanly waits for all
   background consolidation tasks to finish before process exit.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.sessions import Session
from google.genai import types

from ..config import get_history_db_path
from ..observability.logging import log_event
from ..observability.redaction import pseudonymize_identifier, redact_text
from ..observability.tracing import set_safe_span_attributes, start_custom_span
from ..storage import FlightHistoryStore

logger = logging.getLogger("flight_planner.memory.consolidation")


def _scrub_event_for_memory(event: Event) -> Event | None:
    """Return a PII-redacted shallow copy of a textual event suitable for long-term memory."""
    if not event.content or not event.content.parts:
        return None

    clean_parts: list[types.Part] = []
    has_text = False
    for part in event.content.parts:
        if part.text and part.text.strip():
            has_text = True
            clean_parts.append(types.Part.from_text(text=redact_text(part.text).text))
        elif part.function_call:
            clean_parts.append(part)

    if not has_text:
        return None

    return event.model_copy(
        update={"content": types.Content(role=event.content.role, parts=clean_parts)}
    )


def _extract_pilot_preferences(session: Session) -> list[tuple[str, str, str]]:
    """Extract durable `(category, memory_key, memory_value)` preferences from session state."""
    prefs: list[tuple[str, str, str]] = []
    state = session.state or {}

    last_ofp = state.get("last_ofp")
    if isinstance(last_ofp, dict):
        acft = str(last_ofp.get("aircraft_icao") or "").strip().upper()
        if acft:
            prefs.append(("aircraft", "preferred_aircraft", acft))
        orig = str(last_ofp.get("origin") or "").strip().upper()
        if orig:
            prefs.append(("airport", f"frequent_origin_{orig}", orig))
        dest = str(last_ofp.get("destination") or "").strip().upper()
        if dest:
            prefs.append(("airport", f"frequent_destination_{dest}", dest))
        rules = str(last_ofp.get("flight_rules") or "").strip().upper()
        if rules in {"IFR", "VFR"}:
            prefs.append(("flight_rules", "preferred_flight_rules", rules))
        units = str(last_ofp.get("units") or "").strip().upper()
        if units in {"LBS", "KGS"}:
            prefs.append(("units", "preferred_weight_units", units))
        if orig and dest:
            prefs.append(("route", "last_flown_pair", f"{orig} -> {dest} ({acft or 'TBD'})"))

    pending_static = str(state.get("pending_dispatch_static_id") or "").strip()
    if pending_static:
        prefs.append(("dispatch", "last_pending_static_id", pending_static))

    return prefs


class MemoryConsolidationPlugin(BasePlugin):
    """ADK plugin running non-blocking background async tasks to consolidate memory."""

    def __init__(
        self,
        *,
        name: str = "flight_planner_memory_consolidation",
        history_store: FlightHistoryStore | None = None,
    ) -> None:
        super().__init__(name=name)
        self._history_store = history_store
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._last_consolidated_count: dict[str, int] = {}
        self.consolidation_runs: int = 0

    def _get_store(self) -> FlightHistoryStore:
        return self._history_store or FlightHistoryStore(get_history_db_path())

    async def after_run_callback(
        self,
        *,
        invocation_context: InvocationContext,
    ) -> None:
        """Schedule non-blocking background memory consolidation after each run completes."""
        session = invocation_context.session
        event_count = len(session.events)
        prev_count = self._last_consolidated_count.get(session.id, 0)

        # Skip redundant consolidation when no new events occurred
        if event_count <= prev_count and not session.state:
            return

        self._last_consolidated_count[session.id] = event_count
        new_events = list(session.events[prev_count:])

        task = asyncio.create_task(
            self._consolidate_session_async(
                app_name=invocation_context.app_name,
                user_id=invocation_context.user_id,
                session=session,
                new_events=new_events,
                memory_service=invocation_context.memory_service,
            ),
            name=f"memory-consolidate-{session.id[:8]}",
        )
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    async def _consolidate_session_async(
        self,
        *,
        app_name: str,
        user_id: str,
        session: Session,
        new_events: list[Event],
        memory_service: Any,
    ) -> None:
        """Background coroutine indexing session events into ADK MemoryService & SQLite."""
        user_ref = pseudonymize_identifier(user_id, prefix="USER")
        with start_custom_span(
            "flight_planner.memory.consolidate_background",
            attributes={
                "memory.app_name": app_name,
                "memory.user_ref": user_ref,
                "memory.session_id": session.id,
                "memory.new_event_count": len(new_events),
                "memory.has_memory_service": memory_service is not None,
            },
        ) as span:
            events_indexed = 0
            prefs_saved = 0

            # 1. Consolidate PII-scrubbed events into ADK MemoryService / Memory Bank
            if memory_service is not None:
                scrubbed_events = [
                    ev
                    for ev in (_scrub_event_for_memory(e) for e in new_events)
                    if ev is not None
                ]
                if scrubbed_events:
                    try:
                        await memory_service.add_events_to_memory(
                            app_name=app_name,
                            user_id=user_id,
                            events=scrubbed_events,
                            session_id=session.id,
                            custom_metadata={"source": "background_consolidation"},
                        )
                        events_indexed = len(scrubbed_events)
                    except Exception as exc:
                        log_event(
                            logger,
                            logging.WARNING,
                            "memory.consolidation_service_error",
                            "Failed writing consolidated events to ADK MemoryService.",
                            span=span,
                            session_id=session.id,
                            error=str(exc),
                        )

            # 2. Consolidate structured pilot preferences into local SQLite store
            prefs = _extract_pilot_preferences(session)
            if prefs:
                store = self._get_store()
                for category, key, val in prefs:
                    store.upsert_pilot_memory(
                        user_id=user_id,
                        category=category,
                        memory_key=key,
                        memory_value=val,
                        source_session_id=session.id,
                    )
                    prefs_saved += 1

            self.consolidation_runs += 1
            set_safe_span_attributes(
                span,
                {
                    "memory.events_indexed": events_indexed,
                    "memory.preferences_saved": prefs_saved,
                },
            )
            log_event(
                logger,
                logging.INFO,
                "memory.consolidated",
                "Background memory consolidation finished.",
                span=span,
                user_ref=user_ref,
                session_id=session.id,
                events_indexed=events_indexed,
                preferences_saved=prefs_saved,
            )

    async def drain(self, *, timeout: float = 5.0) -> None:
        """Await all in-flight background consolidation tasks (for tests & graceful shutdown)."""
        if not self._pending_tasks:
            return
        pending = list(self._pending_tasks)
        await asyncio.wait_for(
            asyncio.gather(*pending, return_exceptions=True),
            timeout=timeout,
        )

    async def close(self) -> None:
        """Flush all pending background memory consolidation tasks when Runner shuts down."""
        try:
            await self.drain(timeout=4.0)
        except asyncio.TimeoutError:
            log_event(
                logger,
                logging.WARNING,
                "memory.consolidation_drain_timeout",
                "Timed out draining background memory consolidation tasks during shutdown.",
                pending_count=len(self._pending_tasks),
            )
