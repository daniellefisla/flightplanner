#!/bin/sh
# Cloud Run & Docker entrypoint for the Google ADK Web UI (`adk web`).
#
# Uses `exec` so uvicorn becomes PID 1 and receives Cloud Run's SIGTERM
# cleanly (ensuring child stdio MCP servers shut down gracefully).
set -eu

PORT="${PORT:-8080}"
LOG_LEVEL="${ADK_LOG_LEVEL:-info}"

# Ensure ephemeral writable directories exist for SQLite flight history & downloads
mkdir -p "$(dirname "${FLIGHT_HISTORY_DB:-/tmp/flight_planner/flight_history.db}")"
mkdir -p "${DOWNLOADS_DIR:-/tmp/flight_planner/downloads}"

# Build `adk web` arguments cleanly (no shell word-splitting hazards)
set -- \
  --host=0.0.0.0 \
  "--port=${PORT}" \
  --no-reload \
  "--log_level=${LOG_LEVEL}"

# ADK requires BOTH --logo-text and --logo-image-url together when customizing the logo
if [ -n "${ADK_LOGO_TEXT:-}" ] && [ -n "${ADK_LOGO_IMAGE_URL:-}" ]; then
  set -- "$@" "--logo-text=${ADK_LOGO_TEXT}" "--logo-image-url=${ADK_LOGO_IMAGE_URL}"
fi

# ADK forbids combining `--no_use_local_storage` with explicit service URIs.
# Default to in-memory storage on Cloud Run unless external URIs are provided.
HAS_EXPLICIT_URI=0

if [ -n "${SESSION_SERVICE_URI:-}" ]; then
  set -- "$@" "--session_service_uri=${SESSION_SERVICE_URI}"
  HAS_EXPLICIT_URI=1
fi

if [ -n "${ARTIFACT_SERVICE_URI:-}" ]; then
  set -- "$@" "--artifact_service_uri=${ARTIFACT_SERVICE_URI}"
  HAS_EXPLICIT_URI=1
fi

if [ -n "${MEMORY_SERVICE_URI:-}" ]; then
  set -- "$@" "--memory_service_uri=${MEMORY_SERVICE_URI}"
  HAS_EXPLICIT_URI=1
fi

if [ "${HAS_EXPLICIT_URI}" -eq 0 ]; then
  set -- "$@" --no_use_local_storage
elif [ -z "${SESSION_SERVICE_URI:-}" ]; then
  # Avoid attempting local .adk SQLite creation when only artifact/memory URI is set
  set -- "$@" --session_service_uri=memory://
fi

if [ -n "${ALLOW_ORIGINS:-}" ]; then
  set -- "$@" "--allow_origins=${ALLOW_ORIGINS}"
fi

if [ "${ADK_TRACE_TO_CLOUD:-false}" = "true" ]; then
  set -- "$@" --trace_to_cloud
fi

if [ "${ADK_OTEL_TO_CLOUD:-false}" = "true" ]; then
  set -- "$@" --otel_to_cloud
fi

if [ "${ADK_A2A:-false}" = "true" ]; then
  set -- "$@" --a2a
fi

# Point `adk web` at the agents parent directory containing `flight_planner/`
AGENTS_DIR="${ADK_AGENTS_DIR:-/app}"
exec adk web "$@" "${AGENTS_DIR}"
