"""Centralized configuration for the ADK Flight Planner teaching project.

Loads environment variables from a `.env` file (next to the package or at the
repository root) while keeping sensible defaults so the project works cleanly
both in `adk web`, `adk run`, standalone CLI, and unit tests.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from google.adk.agents import LlmAgent

# Resolve directories relative to the repository root so paths stay valid
# regardless of the current working directory when running `adk web` or `pytest`.
PACKAGE_DIR: Path = Path(__file__).resolve().parent
PROJECT_ROOT: Path = PACKAGE_DIR.parent

# Load `.env` from package directory first, then project root (matching ADK's lookup order).
for _env_candidate in (PACKAGE_DIR / ".env", PROJECT_ROOT / ".env"):
    if _env_candidate.exists():
        load_dotenv(_env_candidate, override=False)
        break

APP_NAME: str = "flight_planner"

SIM_ONLY_DISCLAIMER: str = (
    "FLIGHT SIMULATION USE ONLY (MSFS2024) — Do NOT use this tool, its weather "
    "briefings, or its SimBrief flight plans for real-world aviation or navigation."
)

HTTP_USER_AGENT: str = (
    "MSFS2024-ADK-FlightPlanner/1.0 "
    "(Google ADK Teaching Project; Flight Simulation Only)"
)

# Public endpoints (no API keys required)
SIMBRIEF_FETCH_URL: str = "https://www.simbrief.com/api/xml.fetcher.php"
SIMBRIEF_DISPATCH_CUSTOM_URL: str = "https://dispatch.simbrief.com/options/custom"
SIMBRIEF_DISPATCH_EDIT_URL: str = "https://www.simbrief.com/system/dispatch.php"

AWC_BASE_URL: str = "https://aviationweather.gov/api/data"
DATIS_BASE_URL: str = "https://datis.clowd.io/api"
VATSIM_ATIS_URL: str = "https://data.vatsim.net/v3/afv-atis-data.json"


# Strategic model tier defaults (Pro for complex reasoning/orchestration, Flash for fast tool execution)
DEFAULT_PRO_MODEL: str = "gemini-3.1-pro-preview"
DEFAULT_FLASH_MODEL: str = LlmAgent.DEFAULT_MODEL  # e.g. "gemini-3.5-flash"


def get_pro_model_name() -> str:
    """Return the Reasoning / Pro-tier Gemini model ID.

    Reads ``ADK_MODEL_PRO``, then legacy ``ADK_MODEL``, falling back to ``DEFAULT_PRO_MODEL``.
    """
    return (
        os.getenv("ADK_MODEL_PRO", "").strip()
        or os.getenv("ADK_MODEL", "").strip()
        or DEFAULT_PRO_MODEL
    )


def get_flash_model_name() -> str:
    """Return the Fast / Flash-tier Gemini model ID for specialist tool execution.

    Reads ``ADK_MODEL_FLASH``, then legacy ``ADK_MODEL``, falling back to ``DEFAULT_FLASH_MODEL``.
    """
    return (
        os.getenv("ADK_MODEL_FLASH", "").strip()
        or os.getenv("ADK_MODEL", "").strip()
        or DEFAULT_FLASH_MODEL
    )


def get_model_for_role(role: str) -> str:
    """Resolve the strategic model tier for a given agent or task role.

    - ``coordinator`` / ``reasoning`` -> Pro tier (`ADK_MODEL_PRO`)
    - ``weather`` / ``simbrief`` / ``compaction`` / ``fast`` -> Flash tier (`ADK_MODEL_FLASH`)
    """
    normalized = role.strip().lower()
    if normalized in {"coordinator", "flight_dispatcher_agent", "reasoning", "pro"}:
        return get_pro_model_name()
    return get_flash_model_name()


def is_dynamic_model_routing_enabled() -> bool:
    """Return whether dynamic per-request Flash/Pro model routing is enabled."""
    return os.getenv("ADK_DYNAMIC_MODEL_ROUTING", "true").strip().lower() not in {
        "false",
        "0",
        "no",
        "off",
    }


def get_model_name() -> str:
    """Return the default Flash-tier model ID (backward-compatible helper)."""
    return get_flash_model_name()


def get_default_simbrief_id() -> str | None:
    """Return the default SimBrief Pilot ID or username from ``SIMBRIEF_USER_ID``."""
    value = os.getenv("SIMBRIEF_USER_ID", "").strip()
    return value or None


def get_history_db_path() -> Path:
    """Return the SQLite database path used to track past SimBrief flights."""
    configured = os.getenv("FLIGHT_HISTORY_DB", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return PROJECT_ROOT / "data" / "flight_history.db"


def get_downloads_dir() -> Path:
    """Return the default output directory for downloaded OFP files."""
    configured = os.getenv("DOWNLOADS_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return PROJECT_ROOT / "downloads"


def get_http_timeout() -> float:
    """Return the HTTP request timeout in seconds."""
    raw = os.getenv("HTTP_TIMEOUT_SECONDS", "15").strip()
    try:
        timeout = float(raw)
        return timeout if timeout > 0 else 15.0
    except ValueError:
        return 15.0
