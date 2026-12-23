# syntax=docker/dockerfile:1
# -----------------------------------------------------------------------------
# MSFS2024 SimBrief & Aviation Weather Flight Planner — Google ADK Web UI
# Container image designed for local Docker runs and Google Cloud Run.
# -----------------------------------------------------------------------------
FROM python:3.13-slim

# Ensure unbuffered logs (for Cloud Logging) and clean pip installs
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # Cloud Run injects PORT at runtime (defaults to 8080)
    PORT=8080 \
    # Writable ephemeral paths safe for non-root Cloud Run containers
    FLIGHT_HISTORY_DB=/tmp/flight_planner/flight_history.db \
    DOWNLOADS_DIR=/tmp/flight_planner/downloads \
    # Default ADK web UI logging level
    ADK_LOG_LEVEL=info

WORKDIR /app

# Create a non-root user for container security best practices
RUN adduser --disabled-password --gecos "" --home /home/appuser appuser

# Install Python dependencies first to maximize Docker layer caching
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && pip install --no-cache-dir \
       "google-cloud-storage>=2.18.0,<4.0.0" \
       "opentelemetry-exporter-gcp-trace>=1.9.0,<2.0.0"

# Copy the ADK agent package and entrypoint script with non-root ownership
COPY --chown=appuser:appuser flight_planner/ /app/flight_planner/
COPY --chown=appuser:appuser docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod +x /app/docker-entrypoint.sh \
    && mkdir -p /tmp/flight_planner/downloads \
    && chown -R appuser:appuser /tmp/flight_planner

USER appuser

# Cloud Run routes HTTP traffic to $PORT (8080 by default)
EXPOSE 8080

ENTRYPOINT ["/app/docker-entrypoint.sh"]
