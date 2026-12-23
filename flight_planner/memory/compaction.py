"""Conversational history compaction and Gemini context caching configuration for ADK.

Teaching highlights:
1. **Sliding-Window Event Compaction (`EventsCompactionConfig`)**:
   Long flight-planning conversations accumulate verbose METAR/TAF/ATIS and SimBrief
   navlog tool responses. ADK's `EventsCompactionConfig` periodically condenses older
   invocations into a compact `EventCompaction` summary while preserving recent turns
   via `overlap_size`.
2. **Aviation-Aware `BaseEventsSummarizer` (`FlightBriefingEventSummarizer`)**:
   - In LLM mode (when an LLM is supplied), uses a domain-tailored compaction prompt
     that preserves ICAO airports, flight rules, active `static_id`, fuel reserves,
     alternates, ATIS letters, and exact tool names while scrubbing PII.
   - In deterministic mode (no LLM required, or as fallback on LLM failure), builds a
     structured, PII-redacted flight briefing digest directly from the event stream —
     zero extra model latency and 100% testable offline!
3. **Context Caching (`ContextCacheConfig`)**:
   Caches the multi-agent system instructions and MCP/SimBrief tool schemas across
   turns to reduce prompt token usage and latency.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from google.adk.apps.app import ContextCacheConfig, EventsCompactionConfig
from google.adk.apps.base_events_summarizer import BaseEventsSummarizer
from google.adk.apps.compaction import LlmEventSummarizer
from google.adk.events import Event, EventActions
from google.adk.events.event_actions import EventCompaction
from google.adk.models.base_llm import BaseLlm
from google.genai import types

from ..observability.logging import log_event
from ..observability.redaction import redact_text
from ..observability.tracing import set_safe_span_attributes, start_custom_span

logger = logging.getLogger("flight_planner.memory.compaction")

AVIATION_COMPACTION_PROMPT = (
    "You are compacting an MSFS2024 flight-planning conversation between a pilot "
    "and a multi-agent Google ADK dispatcher.\n"
    "Produce a concise, structured summary preserving:\n"
    "1. Primary conversation language.\n"
    "2. Flight parameters: origin/destination/alternate ICAO codes, aircraft type, "
    "IFR/VFR rules, altitude, route, fuel reserve/contingency assumptions, and any "
    "active SimBrief `static_id` or `ofp_id`.\n"
    "3. Key weather & ATIS findings (VMC/IMC status, FAA 1-2-3 alternate requirement, "
    "active runways, ATIS letter).\n"
    "4. Exact tool names invoked and any pending Human-in-the-Loop (HITL) actions.\n"
    "5. Omit raw PII or credentials.\n\n"
    "{conversation_history}"
)

_ICAO_TOKEN_RE = re.compile(r"\b[KCEGLPRVWYZ][A-Z]{3}\b")
_NON_ICAO_WORDS: frozenset[str] = frozenset(
    {
        "CALL", "CHAT", "CITY", "CODE", "COPY", "COST", "CREW",
        "EAST", "EDIT", "ELSE", "EVEN", "EVER", "EXIT",
        "GATE", "GIVE", "GOOD", "GUST",
        "KEEP", "KEYS", "KILO", "KIND", "KNOT", "KNOW",
        "LAND", "LAST", "LEFT", "LIKE", "LINE", "LINK", "LIST", "LIVE", "LOAD", "LONG", "LOOK",
        "PART", "PASS", "PAST", "PATH", "PLAN", "PLAY", "PLUS", "PORT", "PULL", "PUSH",
        "RAIN", "RAMP", "RATE", "READ", "REAL", "RISK", "ROLE", "RULE",
        "VERY", "VIEW",
        "WAIT", "WANT", "WARM", "WEEK", "WELL", "WERE", "WEST", "WHAT", "WHEN", "WILL", "WIND", "WITH", "WORD", "WORK",
        "YEAR", "YOUR",
        "ZERO", "ZONE",
    }
)
_STATIC_ID_RE = re.compile(r"\bADK_[A-Z0-9_]+\b")


def _extract_icaos(text: str) -> set[str]:
    return {t for t in _ICAO_TOKEN_RE.findall(text) if t not in _NON_ICAO_WORDS}


def _extract_deterministic_summary(events: list[Event]) -> str:
    """Build a compact, PII-scrubbed aviation summary directly from ADK events."""
    user_turns: list[str] = []
    assistant_turns: list[str] = []
    tools_called: list[str] = []
    icaos: set[str] = set()
    static_ids: set[str] = set()

    for ev in events:
        if not ev.content or not ev.content.parts:
            continue
        for part in ev.content.parts:
            if part.function_call and part.function_call.name:
                if part.function_call.name not in tools_called:
                    tools_called.append(part.function_call.name)
                if isinstance(part.function_call.args, dict):
                    arg_text = " ".join(str(v) for v in part.function_call.args.values())
                    icaos.update(_extract_icaos(arg_text.upper()))
                    static_ids.update(_STATIC_ID_RE.findall(arg_text))
            elif part.text:
                cleaned = redact_text(" ".join(part.text.split())).text
                icaos.update(_extract_icaos(cleaned))
                static_ids.update(_STATIC_ID_RE.findall(cleaned))
                snippet = cleaned[:220] + ("..." if len(cleaned) > 220 else "")
                if ev.author == "user":
                    user_turns.append(snippet)
                else:
                    assistant_turns.append(f"[{ev.author}] {snippet}")

    lines: list[str] = [
        "Compacted Flight-Planning Context Summary (MSFS2024 Simulation Only):",
        f"- Events compacted: {len(events)}",
    ]
    if icaos:
        lines.append(f"- Referenced airports (ICAO): {', '.join(sorted(icaos)[:12])}")
    if static_ids:
        lines.append(f"- Tracked SimBrief static_ids: {', '.join(sorted(static_ids)[:6])}")
    if tools_called:
        lines.append(f"- Tools invoked: {', '.join(tools_called)}")
    if user_turns:
        lines.append("- Pilot requests:")
        for turn in user_turns[-4:]:
            lines.append(f"  * {turn}")
    if assistant_turns:
        lines.append("- Key dispatcher outcomes:")
        for turn in assistant_turns[-3:]:
            lines.append(f"  * {turn}")

    return "\n".join(lines)


class FlightBriefingEventSummarizer(BaseEventsSummarizer):
    """Aviation-aware ADK `BaseEventsSummarizer` with optional LLM mode and PII scrubbing.

    When `llm` is provided, delegates summarization to ADK's `LlmEventSummarizer`
    with our aviation prompt and falls back gracefully to deterministic compaction
    if the model call fails. When `llm` is omitted, performs fast, zero-cost
    deterministic compaction directly from the event stream.
    """

    def __init__(self, *, llm: BaseLlm | None = None) -> None:
        self._llm_summarizer = (
            LlmEventSummarizer(llm=llm, prompt_template=AVIATION_COMPACTION_PROMPT)
            if llm is not None
            else None
        )

    async def maybe_summarize_events(self, *, events: list[Event]) -> Event | None:
        if not events:
            return None

        mode = "llm" if self._llm_summarizer is not None else "deterministic"
        with start_custom_span(
            "flight_planner.memory.compact_events",
            attributes={
                "compaction.event_count": len(events),
                "compaction.mode": mode,
            },
        ) as span:
            if self._llm_summarizer is not None:
                try:
                    compacted_event = await self._llm_summarizer.maybe_summarize_events(
                        events=events
                    )
                    if (
                        compacted_event is not None
                        and compacted_event.actions
                        and compacted_event.actions.compaction
                        and compacted_event.actions.compaction.compacted_content
                    ):
                        # Scrub any PII from LLM-produced summary before saving to session
                        comp_content = compacted_event.actions.compaction.compacted_content
                        if comp_content.parts:
                            comp_content.parts = [
                                types.Part.from_text(text=redact_text(p.text).text)
                                if p.text
                                else p
                                for p in comp_content.parts
                            ]
                        set_safe_span_attributes(span, {"compaction.outcome": "llm_success"})
                        log_event(
                            logger,
                            logging.INFO,
                            "memory.compaction",
                            "Compacted conversation events using aviation LLM summarizer.",
                            span=span,
                            event_count=len(events),
                            mode="llm",
                        )
                        return compacted_event
                except Exception as exc:
                    log_event(
                        logger,
                        logging.WARNING,
                        "memory.compaction_llm_fallback",
                        "LLM compaction failed; falling back to deterministic aviation summary.",
                        span=span,
                        error=str(exc),
                    )

            summary_text = _extract_deterministic_summary(events)
            compaction = EventCompaction(
                start_timestamp=events[0].timestamp,
                end_timestamp=events[-1].timestamp,
                compacted_content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=summary_text)],
                ),
            )
            set_safe_span_attributes(
                span,
                {
                    "compaction.outcome": "deterministic_success",
                    "compaction.summary_chars": len(summary_text),
                },
            )
            log_event(
                logger,
                logging.INFO,
                "memory.compaction",
                "Compacted conversation events using deterministic aviation summarizer.",
                span=span,
                event_count=len(events),
                summary_chars=len(summary_text),
                mode="deterministic",
            )
            return Event(
                author="user",
                actions=EventActions(compaction=compaction),
                invocation_id=Event.new_id(),
            )


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
        return parsed if parsed >= minimum else default
    except ValueError:
        return default


def build_compaction_config(
    *,
    compaction_interval: int | None = None,
    overlap_size: int | None = None,
    summarizer: BaseEventsSummarizer | None = None,
    llm: BaseLlm | None = None,
) -> EventsCompactionConfig:
    """Create ADK `EventsCompactionConfig` with sliding-window compaction defaults."""
    resolved_interval = (
        compaction_interval
        if compaction_interval is not None
        else _env_int("ADK_COMPACTION_INTERVAL", 5, minimum=1)
    )
    resolved_overlap = (
        overlap_size
        if overlap_size is not None
        else _env_int("ADK_COMPACTION_OVERLAP", 1, minimum=0)
    )
    resolved_summarizer = summarizer or FlightBriefingEventSummarizer(llm=llm)
    return EventsCompactionConfig(
        summarizer=resolved_summarizer,
        compaction_interval=resolved_interval,
        overlap_size=resolved_overlap,
    )


def build_context_cache_config(
    *,
    enabled: bool | None = None,
    min_tokens: int | None = None,
    ttl_seconds: int | None = None,
    cache_intervals: int | None = None,
) -> ContextCacheConfig | None:
    """Create ADK `ContextCacheConfig` for caching system instructions and tool schemas."""
    is_enabled = (
        enabled
        if enabled is not None
        else os.getenv("ADK_CONTEXT_CACHE_ENABLED", "true").strip().lower()
        not in {"false", "0", "no", "off"}
    )
    if not is_enabled:
        return None

    return ContextCacheConfig(
        min_tokens=(
            min_tokens
            if min_tokens is not None
            else _env_int("ADK_CONTEXT_CACHE_MIN_TOKENS", 2048, minimum=0)
        ),
        ttl_seconds=(
            ttl_seconds
            if ttl_seconds is not None
            else _env_int("ADK_CONTEXT_CACHE_TTL", 1800, minimum=60)
        ),
        cache_intervals=(
            cache_intervals
            if cache_intervals is not None
            else _env_int("ADK_CONTEXT_CACHE_INTERVALS", 10, minimum=1)
        ),
    )
