"""Strategic Model Routing (Flash vs. Pro) for Google ADK multi-agent orchestration.

Combines two complementary model-routing layers:
1. **Static Role-Based Tiering**:
   - `flight_dispatcher_agent` (Root Coordinator) defaults to **Pro** (`ADK_MODEL_PRO`,
     e.g. `gemini-3.1-pro-preview`) for multi-step flight planning synthesis, regulatory
     reasoning (FAA 1-2-3 alternates, VFR-into-IMC safety trade-offs), and delegation.
   - `weather_briefing_agent` and `simbrief_ops_agent` (Specialist Sub-Agents) default
     to **Flash** (`ADK_MODEL_FLASH`, e.g. `gemini-3.5-flash`) for low-latency, low-cost
     structured MCP and SimBrief API tool execution.
2. **Dynamic Per-Request Routing (`ModelRoutingPlugin`)**:
   - Runs in ADK's `before_model_callback` BEFORE `ObservabilityPlugin` so the final
     routed model is reflected in both LLM dispatch (`llm_request.model`) and telemetry.
   - **Cost Optimization (Pro -> Flash downgrade)**: Simple single-intent lookups on the
     coordinator (e.g., "what is the METAR at KJFK?", "download my PDF", "list my flights",
     "my SimBrief ID is 123456") dynamically route to **Flash**.
   - **Safety/Reasoning Escalation (Flash -> Pro upgrade)**: Complex multi-airport
     hazardous weather analysis (e.g., SIGMETs / VFR-into-IMC / cross-check trade-offs)
     on `weather_briefing_agent` dynamically escalates to **Pro**.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Literal

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin

from .config import (
    get_flash_model_name,
    get_pro_model_name,
    is_dynamic_model_routing_enabled,
)
from .observability.logging import log_event
from .observability.tracing import start_custom_span

logger = logging.getLogger("flight_planner.model_routing")

ModelTier = Literal["pro", "flash"]

# Simple, single-intent lookup patterns suitable for fast Flash-tier execution
_SIMPLE_LOOKUP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:set|save|use)\b.*\bsimbrief\b.*\bid\b", re.IGNORECASE),
    re.compile(r"\bmy\s+simbrief\s+(?:pilot\s+)?id\s+is\b", re.IGNORECASE),
    re.compile(r"\b(?:download|export|save)\b.*\b(?:pdf|txt|pln|kneeboard)\b", re.IGNORECASE),
    re.compile(r"\b(?:list|show|view)\b.*\b(?:history|tracked|past\s+flights|latest\s+flight)\b", re.IGNORECASE),
    re.compile(r"\b(?:get|fetch|check|what\s+is|whats)\b.*\b(?:metar|taf|atis)\b", re.IGNORECASE),
    re.compile(r"\b(?:i\s+)?(?:clicked\s+)?generated\b", re.IGNORECASE),
)

# High-complexity planning / multi-factor reasoning signals that warrant Pro tier
_COMPLEX_REASONING_KEYWORDS: tuple[str, ...] = (
    "plan a",
    "plan an",
    "create a flight",
    "new flight",
    "alternate",
    "1-2-3",
    "123 rule",
    "fuel reserve",
    "contingency",
    "cross-check",
    "cross check",
    "compare",
    "trade-off",
    "tradeoff",
    "recommend",
    "vfr into imc",
    "imc",
    "sigmet",
    "turbulence",
    "icing",
    "storm",
    "thunderstorm",
    "edit",
    "modify",
    "divert",
    "explain why",
)

# Severe weather / safety synthesis keywords that trigger Flash -> Pro escalation on weather_briefing_agent
_WEATHER_ESCALATION_KEYWORDS: tuple[str, ...] = (
    "sigmet",
    "vfr into imc",
    "imc",
    "thunderstorm",
    "icing",
    "cross-check",
    "cross check",
    "1-2-3",
    "alternate",
    "safe to fly vfr",
)

_ICAO_RE = re.compile(r"\b[KCEGLPRVWYZ][A-Z]{3}\b")

# Common 4-letter English/aviation words that match the ICAO regex shape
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


def _extract_icao_codes(text: str) -> set[str]:
    """Extract likely 4-letter ICAO airport codes without matching common English words."""
    return {
        tok
        for tok in _ICAO_RE.findall(text.upper())
        if tok not in _NON_ICAO_WORDS
    }


@dataclass(frozen=True)
class ModelRoutingPolicy:
    """Configuration for Flash vs. Pro strategic routing."""

    pro_model: str
    flash_model: str
    dynamic_routing_enabled: bool = True
    long_context_message_threshold: int = 10

    @classmethod
    def from_env(
        cls,
        *,
        pro_model: str | None = None,
        flash_model: str | None = None,
        dynamic_routing_enabled: bool | None = None,
    ) -> ModelRoutingPolicy:
        return cls(
            pro_model=pro_model or get_pro_model_name(),
            flash_model=flash_model or get_flash_model_name(),
            dynamic_routing_enabled=(
                dynamic_routing_enabled
                if dynamic_routing_enabled is not None
                else is_dynamic_model_routing_enabled()
            ),
        )


@dataclass(frozen=True)
class RoutingDecision:
    """Auditable outcome of a single strategic model-routing evaluation."""

    agent_name: str
    tier: ModelTier
    target_model: str
    reason: str
    complexity_score: int
    escalated: bool = False
    downgraded: bool = False


def _extract_latest_user_text(llm_request: LlmRequest) -> str:
    """Return the most recent user-authored text turn from an `LlmRequest`."""
    for content in reversed(llm_request.contents or []):
        if content.role == "user" and content.parts:
            texts = [p.text.strip() for p in content.parts if p.text and p.text.strip()]
            if texts:
                return " ".join(texts)
    return ""


def evaluate_routing_decision(
    *,
    agent_name: str,
    user_text: str,
    message_count: int,
    policy: ModelRoutingPolicy,
) -> RoutingDecision:
    """Deterministically select `pro` vs. `flash` tier for the current agent & request."""
    text_lower = user_text.lower().strip()
    matched_complex = [kw for kw in _COMPLEX_REASONING_KEYWORDS if kw in text_lower]
    icao_count = len(_extract_icao_codes(user_text))

    complexity_score = len(matched_complex) * 2
    if icao_count >= 2:
        complexity_score += 2
    if len(user_text) > 180:
        complexity_score += 1
    if message_count >= policy.long_context_message_threshold:
        complexity_score += 1

    # Static role baseline when dynamic routing is disabled
    if not policy.dynamic_routing_enabled:
        if agent_name == "flight_dispatcher_agent":
            return RoutingDecision(
                agent_name=agent_name,
                tier="pro",
                target_model=policy.pro_model,
                reason="static_coordinator_pro",
                complexity_score=complexity_score,
            )
        return RoutingDecision(
            agent_name=agent_name,
            tier="flash",
            target_model=policy.flash_model,
            reason="static_specialist_flash",
            complexity_score=complexity_score,
        )

    # 1. Root Coordinator (Pro baseline, with cost-saving Flash downgrade on simple lookups)
    if agent_name == "flight_dispatcher_agent":
        is_simple_lookup = any(p.search(user_text) for p in _SIMPLE_LOOKUP_PATTERNS)
        if is_simple_lookup and not matched_complex and icao_count <= 1 and len(user_text) <= 140:
            return RoutingDecision(
                agent_name=agent_name,
                tier="flash",
                target_model=policy.flash_model,
                reason="coordinator_downgraded_simple_lookup",
                complexity_score=complexity_score,
                downgraded=True,
            )
        return RoutingDecision(
            agent_name=agent_name,
            tier="pro",
            target_model=policy.pro_model,
            reason="coordinator_reasoning_synthesis",
            complexity_score=complexity_score,
        )

    # 2. Weather & ATIS Specialist (Flash baseline, escalates to Pro for hazardous/multi-factor analysis)
    if agent_name == "weather_briefing_agent":
        wx_triggers = [kw for kw in _WEATHER_ESCALATION_KEYWORDS if kw in text_lower]
        if len(wx_triggers) >= 2 or (wx_triggers and icao_count >= 2):
            return RoutingDecision(
                agent_name=agent_name,
                tier="pro",
                target_model=policy.pro_model,
                reason="weather_escalated_complex_hazard_analysis",
                complexity_score=complexity_score,
                escalated=True,
            )
        return RoutingDecision(
            agent_name=agent_name,
            tier="flash",
            target_model=policy.flash_model,
            reason="weather_fast_mcp_execution",
            complexity_score=complexity_score,
        )

    # 3. SimBrief Operations Specialist (Flash optimized for structured API & URL tool calls)
    return RoutingDecision(
        agent_name=agent_name,
        tier="flash",
        target_model=policy.flash_model,
        reason="simbrief_fast_tool_execution",
        complexity_score=complexity_score,
    )


class ModelRoutingPlugin(BasePlugin):
    """ADK plugin implementing dynamic Flash/Pro strategic routing in `before_model_callback`.

    Register this plugin BEFORE `ObservabilityPlugin` on `App(plugins=[...])` so
    downstream model spans and logs record the final routed model ID.
    """

    def __init__(
        self,
        *,
        name: str = "flight_planner_model_routing",
        policy: ModelRoutingPolicy | None = None,
    ) -> None:
        super().__init__(name=name)
        self.policy = policy or ModelRoutingPolicy.from_env()

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        user_text = _extract_latest_user_text(llm_request)
        decision = evaluate_routing_decision(
            agent_name=callback_context.agent_name,
            user_text=user_text,
            message_count=len(llm_request.contents or []),
            policy=self.policy,
        )

        previous_model = llm_request.model or ""
        llm_request.model = decision.target_model

        with start_custom_span(
            "flight_planner.routing.select_model",
            attributes={
                "routing.agent_name": decision.agent_name,
                "routing.tier": decision.tier,
                "routing.previous_model": previous_model,
                "routing.target_model": decision.target_model,
                "routing.reason": decision.reason,
                "routing.complexity_score": decision.complexity_score,
                "routing.escalated": decision.escalated,
                "routing.downgraded": decision.downgraded,
            },
        ) as span:
            log_event(
                logger,
                logging.INFO,
                "model.routed",
                f"Routed agent '{decision.agent_name}' to {decision.tier} model '{decision.target_model}'.",
                span=span,
                agent_name=decision.agent_name,
                tier=decision.tier,
                target_model=decision.target_model,
                previous_model=previous_model,
                reason=decision.reason,
                complexity_score=decision.complexity_score,
                escalated=decision.escalated,
                downgraded=decision.downgraded,
            )

        routing_log = list(callback_context.state.get("temp:model_routing", []))
        routing_log.append(
            {
                "agent": decision.agent_name,
                "tier": decision.tier,
                "model": decision.target_model,
                "reason": decision.reason,
                "complexity_score": decision.complexity_score,
                "escalated": decision.escalated,
                "downgraded": decision.downgraded,
            }
        )
        callback_context.state["temp:model_routing"] = routing_log
        return None
