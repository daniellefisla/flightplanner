# MSFS2024 SimBrief & Aviation Weather Flight Planner — Google ADK Teaching Project

> **FLIGHT SIMULATION USE ONLY (MSFS2024):** This project, its weather briefings, and its SimBrief Operational Flight Plans (OFPs) are strictly for desktop flight simulation and educational purposes. **Never use for real-world aviation or navigation.**

An end-to-end, open-source **Google Agent Development Kit (`google-adk`)** teaching project for Microsoft Flight Simulator 2024 (MSFS2024) pilots and AI engineers. It demonstrates how to design, build, run, and test a realistic multi-agent application combining:

- **Multi-agent Coordinator + Specialist delegation (`sub_agents`)**
- **Building & consuming a real Python MCP Server (`mcp.server.mcpserver.MCPServer` + ADK `McpToolset`)**
- **Custom ADK Python tools with `ToolContext`, scoped session state (`user:`, `temp:`, shared state), and ADK Session Artifacts (`save_artifact`)**
- **Deterministic domain logic separated from LLM orchestration** (FAA 1-2-3 IFR alternate rule, 30/45-min fuel reserves, VMC vs. IMC evaluation, wind-aligned runway recommendations)
- **Human-in-the-Loop (HITL) workflow design** around SimBrief's browser-confirmed flight generation model
- **Offline, deterministic `pytest` coverage** using `InMemoryRunner`, `FakeLlm`, `httpx.MockTransport`, and a live stdio `McpToolset` protocol test

---

## Architecture Overview

```mermaid
flowchart TD
    User["Pilot (adk web / adk run / run_cli.py)"] --> Root["flight_dispatcher_agent<br/>(Root Coordinator LlmAgent)"]

    Root -->|"Delegate weather & ATIS"| WxAgent["weather_briefing_agent<br/>(Specialist LlmAgent)"]
    Root -->|"Delegate SimBrief ops"| SbAgent["simbrief_ops_agent<br/>(Specialist LlmAgent)"]
    Root -->|"Planning tools"| PlanTools["set_simbrief_user_id<br/>plan_flight_assumptions"]

    WxAgent -->|"ADK McpToolset (stdio)"| McpServer["aviation_weather_server.py<br/>(Python MCP Server)"]
    McpServer --> NOAA["NOAA aviationweather.gov<br/>(METAR, TAF, PIREP, SIGMET, Airports)"]
    McpServer --> DATIS["FAA D-ATIS<br/>(datis.clowd.io)"]
    McpServer --> VATSIM["VATSIM Live ATIS<br/>(data.vatsim.net)"]

    SbAgent -->|"Custom ADK Tools + ToolContext"| SbTools["get_latest_flight / get_flight_by_static_id<br/>list_tracked_flights<br/>build_dispatch_url / build_edit_url<br/>download_ofp_artifact (PDF, TXT, .pln)"]
    SbTools --> SimBriefRead["SimBrief Public JSON API<br/>(xml.fetcher.php?json=1)"]
    SbTools --> SimBriefHITL["Pre-filled Browser Dispatch/Edit URL<br/>(Human-in-the-Loop Confirmation)"]
    SbTools --> SQLite["Local SQLite Flight Log<br/>(data/flight_history.db)"]
    SbTools --> Artifacts["Disk (./downloads) +<br/>ADK Session Artifacts"]
```

---

## Google ADK Concepts Taught (Code Map)

Use this table as a guided curriculum through the codebase:

| ADK Concept | Where to Read It | What It Teaches |
| :--- | :--- | :--- |
| **ADK App & CLI Discovery** | [flight_planner/\_\_init\_\_.py](flight_planner/__init__.py), [flight_planner/agent.py](flight_planner/agent.py) | Exporting `root_agent` and `app = App(name="flight_planner", ...)` so `adk web .`, `adk run flight_planner`, and `adk api_server .` work automatically. |
| **Multi-Agent Transfer (`sub_agents`)** | [flight_planner/agent.py](flight_planner/agent.py), [flight_planner/sub_agents/](flight_planner/sub_agents/) | Writing crisp `description` boundaries so the root coordinator delegates accurately and sub-agents hand control back cleanly. |
| **MCP Server + ADK `McpToolset`** | [flight_planner/mcp_servers/aviation_weather_server.py](flight_planner/mcp_servers/aviation_weather_server.py), [flight_planner/sub_agents/weather_agent.py](flight_planner/sub_agents/weather_agent.py) | Writing a real stdio Python MCP server (`MCPServer`) with strict stderr logging hygiene and consuming it via `McpToolset` + `StdioConnectionParams`. |
| **Custom Tools & `ToolContext`** | [flight_planner/tools/simbrief_tools.py](flight_planner/tools/simbrief_tools.py) | Typing & docstrings for tool schema generation, annotation-based `ToolContext` injection, and dependency injection for testing. |
| **Scoped Session State & `{var?}` Templates** | [flight_planner/tools/simbrief_tools.py](flight_planner/tools/simbrief_tools.py), [flight_planner/sub_agents/weather_agent.py](flight_planner/sub_agents/weather_agent.py) | Using `user:simbrief_user_id` (user-scoped), `last_ofp` (cross-agent shared state), `temp:tool_audit` (invocation-scoped), and optional `{last_ofp?}` templates. |
| **ADK Session Artifacts** | [flight_planner/tools/simbrief_tools.py](flight_planner/tools/simbrief_tools.py) (`download_ofp_artifact`) | Calling `await tool_context.save_artifact(filename, types.Part.from_bytes(...))` so PDFs, `.pln`, and `.txt` kneeboards appear in `adk web`'s Artifacts panel. |
| **Agent Lifecycle Callbacks & Plugin** | [flight_planner/callbacks.py](flight_planner/callbacks.py), [flight_planner/observability/plugin.py](flight_planner/observability/plugin.py) | Using `before_tool_callback` / `after_tool_callback` and an app-wide `BasePlugin` (`ObservabilityPlugin`) for intent-vs-outcome auditing, custom OTel spans, and active PII redaction. |
| **Strategic Model Routing (Flash vs. Pro)** | [flight_planner/model_routing.py](flight_planner/model_routing.py), [flight_planner/agent.py](flight_planner/agent.py) | Role-based Pro (`flight_dispatcher_agent`) vs. Flash (`weather_briefing_agent`, `simbrief_ops_agent`) tiers plus dynamic per-request `ModelRoutingPlugin` downgrade/escalation in `before_model_callback`. |
| **Context Compaction, Caching & Async Memory** | [flight_planner/memory/](flight_planner/memory/), [flight_planner/agent.py](flight_planner/agent.py) | Native ADK `EventsCompactionConfig` (`FlightBriefingEventSummarizer`), `ContextCacheConfig`, `preload_memory` / `load_memory`, and `MemoryConsolidationPlugin` running non-blocking background `asyncio` tasks. |
| **Structured JSON Logging, OTel & PII Redaction** | [flight_planner/observability/](flight_planner/observability/) | Emitting Cloud-Logging-compatible JSON with trace correlation (`logging.googleapis.com/trace`), custom OpenTelemetry spans, and active defense-in-depth PII scrubbing. |
| **Human-in-the-Loop (HITL) Design** | [flight_planner/services/simbrief_client.py](flight_planner/services/simbrief_client.py), [flight_planner/tools/simbrief_tools.py](flight_planner/tools/simbrief_tools.py) | Turning SimBrief's browser-session write restriction into a clean tracked HITL flow (`build_dispatch_url` -> user clicks Generate -> `get_flight_by_static_id`). |
| **Deterministic Rules vs. LLM Reasoning** | [flight_planner/planning.py](flight_planner/planning.py), [flight_planner/models.py](flight_planner/models.py) | Keeping Pydantic validation, FAA 1-2-3 math, VMC/IMC rules, and headwind math in pure unit-tested Python instead of prompting the LLM to guess. |
| **Programmatic Runner (`InMemoryRunner`)** | [run_cli.py](run_cli.py) | Running an ADK `App` from your own Python script with event streaming and clean `await runner.close()` teardown. |
| **Testing ADK Agents Offline** | [tests/test_adk_agents.py](tests/test_adk_agents.py), [tests/test_mcp_server.py](tests/test_mcp_server.py) | Testing multi-agent handoffs, tool calls, state, artifacts, and stdio MCP tool discovery in `pytest` without API keys or internet access. |

---

## Features Implemented

1. **Connect via SimBrief Pilot ID or Username (No API Key Needed)**
   - Reads `SIMBRIEF_USER_ID` from `.env` or accepts it conversationally and saves it to `user:simbrief_user_id`.
   - Fetches full Operational Flight Plans via `https://www.simbrief.com/api/xml.fetcher.php?userid={ID}&json=1` (auto-detecting numeric `userid` vs `username`).
2. **View Latest Flight & Local Tracked Flight History**
   - SimBrief's public API only serves the latest OFP (or a specific `&static_id=...`). Every fetched or drafted flight is logged into a lightweight local SQLite database (`data/flight_history.db`) with cached OFP snapshots so you can list past flights and retrieve archived plans.
3. **Download OFP Artifacts (PDF, TXT Kneeboard, MSFS2024 `.pln`)**
   - `pdf`: Downloads SimBrief's official OFP PDF briefing.
   - `msfs_pln` (or `pln`): Downloads the ready-to-load MSFS2024 / MSFS2020 `.pln` flight plan (preferring `mfs24` when present, falling back to `mfs`).
   - `txt`: Renders a clean, cockpit-ready MSFS2024 kneeboard briefing `.txt` from the OFP JSON (plus `txt_full` to strip SimBrief's full HTML briefing to plain text).
   - Saves files both to `./downloads/` AND as versioned **ADK Session Artifacts**.
4. **Guided Flight Creation (IFR & VFR) with Human-in-the-Loop (HITL)**
   - Asks conversationally for origin, destination, aircraft type, IFR/VFR, and preferences.
   - Applies transparent planning assumptions:
     - **IFR:** FAA 1-2-3 rule for alternates, 45-min reserve (`resvrule=45`), 5% contingency (`contpct=5`), nearby alternate suggestion.
     - **VFR:** 30-min Day VFR / 45-min Night VFR reserve, `flightrules=v`, automatic `route=DCT` default for SimBrief compatibility, and live **VMC vs. IMC hazard check** (warns if departure or arrival is IFR/LIFR!).
   - Emits a pre-filled `https://dispatch.simbrief.com/options/custom?...` link with a unique `static_id`. After you click **Generate Flight** in SimBrief, tell the agent and it automatically pulls the generated OFP by `static_id`.
5. **Edit Existing Flights (Direct Browser Edit + Conversational Merge)**
   - Provides SimBrief's direct editor URL (`https://www.simbrief.com/system/dispatch.php?editflight=last&static_id=...`) **and** supports conversational edits (e.g., *"change my alternate to KSJC and add 1500 lbs extra fuel"*) by merging overrides onto your existing OFP into a new pre-filled custom URL.
6. **Live Aviation Weather & 3-Tier ATIS Verification (MCP Server)**
   - **NOAA Aviation Weather Center** (`aviationweather.gov`): METAR, TAF, PIREPs, SIGMETs, and airport runway metadata (with custom `User-Agent` header and HTTP 204 handling).
   - **Automatic 3-Tier ATIS Fallback:**
     1. Real-world **FAA D-ATIS** (`datis.clowd.io/api/{ICAO}`) for major US airports
     2. Live **VATSIM Network ATIS** (`data.vatsim.net/v3/afv-atis-data.json`) for international / staffed virtual airports
     3. Live **NOAA METAR fallback** for smaller GA or unstaffed airports
   - Cross-checks SimBrief's bundled METAR against live METAR/ATIS to flag stale winds, altimeter changes, or runway shifts.

---

## Project Structure

```text
flightplanner/
├── README.md
├── requirements.txt
├── pyproject.toml
├── .env.example
├── .gitignore
├── Dockerfile                                 # Non-root Cloud Run container image for ADK Web UI
├── docker-entrypoint.sh                       # Cloud Run entrypoint (PORT, probes, storage flags)
├── .dockerignore                              # Keeps secrets, .venv, and state out of images
├── cloudbuild.yaml                            # GCP Cloud Build CI/CD pipeline (pytest -> Docker -> Terraform)
├── .github/workflows/ci.yml                   # GitHub Actions CI/CD (pytest, Docker, Terraform, WIF deploy)
├── terraform/                                 # Declarative GCP Terraform IaC (Cloud Run, IAM, AR, GCS, Secret Manager)
│   ├── versions.tf / variables.tf / outputs.tf
│   ├── apis.tf / iam.tf / storage.tf / secrets.tf / cloud_run.tf
│   └── terraform.tfvars.example / backend.hcl.example / README.md
├── run_cli.py                                 # Programmatic ADK InMemoryRunner CLI
├── flight_planner/                            # ADK-discoverable agent package
│   ├── __init__.py                            # Re-exports `agent` for ADK CLI
│   ├── agent.py                               # `root_agent` (Coordinator) & `app`
│   ├── config.py                              # `.env` loader, endpoints, paths, disclaimer
│   ├── models.py                              # Pydantic v2 domain models
│   ├── storage.py                             # Local SQLite flight history store
│   ├── planning.py                            # FAA 1-2-3, reserves, VMC/IMC, runways, kneeboard TXT
│   ├── model_routing.py                       # Strategic Flash vs. Pro routing policy & `ModelRoutingPlugin`
│   ├── callbacks.py                           # ADK before/after tool PII-safe audit callbacks
│   ├── observability/                         # Structured JSON logging, custom OTel spans, active PII redaction
│   │   ├── redaction.py                       # Luhn CC, email, SSN, phone, API key, & pilot ID pseudonymizer
│   │   ├── logging.py                         # Cloud Logging JSON formatter with OTel trace correlation
│   │   ├── tracing.py                         # Custom OpenTelemetry spans & Cloud Trace export
│   │   └── plugin.py                          # App-wide ADK `ObservabilityPlugin` (BasePlugin)
│   ├── memory/                                # Context compaction, context caching, & async memory consolidation
│   │   ├── compaction.py                      # `FlightBriefingEventSummarizer`, `EventsCompactionConfig`, `ContextCacheConfig`
│   │   └── consolidation.py                   # `MemoryConsolidationPlugin` (background asyncio memory tasks)
│   ├── services/
│   │   ├── simbrief_client.py                 # Async SimBrief JSON fetcher, URL builders, downloader
│   │   └── weather_client.py                  # Async NOAA AWC, FAA D-ATIS, VATSIM ATIS client
│   ├── tools/
│   │   └── simbrief_tools.py                  # ADK Python tools with ToolContext & save_artifact
│   ├── sub_agents/
│   │   ├── weather_agent.py                   # `weather_briefing_agent` (ADK McpToolset)
│   │   └── simbrief_agent.py                  # `simbrief_ops_agent` (SimBrief Python tools)
│   └── mcp_servers/
│       └── aviation_weather_server.py         # Standalone Python MCP Server (stdio / HTTP)
└── tests/
    ├── conftest.py                            # Realistic SimBrief, NOAA, D-ATIS, VATSIM fixtures
    ├── test_models_and_storage.py
    ├── test_planning.py
    ├── test_simbrief_client.py
    ├── test_weather_client.py
    ├── test_simbrief_tools.py
    ├── test_mcp_server.py                     # Real stdio MCP protocol test via ADK McpToolset
    └── test_adk_agents.py                     # Full ADK InMemoryRunner + FakeLlm multi-agent tests
```

---

## Quickstart Setup

### 1. Activate the Virtual Environment & Install Dependencies

Requires **Python 3.11+** (tested with Python 3.13 and `google-adk 2.17.x`).

```bash
# Activate the existing .venv (or create one with `python3 -m venv .venv`)
source .venv/bin/activate

# Install dependencies
pip install -r requirements.txt
```

### 2. Configure Environment Variables

Copy `.env.example` to `.env` and add your Gemini API key (or Vertex AI project) and optional SimBrief Pilot ID:

```bash
cp .env.example .env
```

Edit `.env`:

```bash
GOOGLE_GENAI_USE_ENTERPRISE=FALSE
GOOGLE_API_KEY=your_gemini_api_key_here
SIMBRIEF_USER_ID=123456   # Optional: your numeric SimBrief Pilot ID or username
```

> **Tip:** To find your numeric SimBrief Pilot ID, log in at [dispatch.simbrief.com](https://dispatch.simbrief.com/) and check **Account Settings -> Pilot ID**. You can also skip setting `SIMBRIEF_USER_ID` in `.env` and simply tell the agent your ID in chat.

---

## Running the Project

### Option 1: ADK Dev Web UI (Recommended for Teaching & Demos)

Inspect live agent transfers, MCP tool calls, session state deltas, and saved PDF/TXT/`.pln` artifacts visually in your browser:

```bash
source .venv/bin/activate
adk web .
```

Open `http://localhost:8000` and select **`flight_planner`** from the dropdown.

### Option 2: ADK Terminal Runner

```bash
source .venv/bin/activate
adk run flight_planner
```

### Option 3: Custom Programmatic Python CLI

Shows how to wire `InMemoryRunner(app=app)` in your own Python application:

```bash
source .venv/bin/activate
python run_cli.py
```

### Option 4: Run the Aviation Weather MCP Server Standalone

You can also inspect or reuse the bundled MCP server independently (over `stdio` or `streamable-http`):

```bash
source .venv/bin/activate
python -m flight_planner.mcp_servers.aviation_weather_server --transport stdio
```

---

## Example Conversations to Try

### 1. View Latest SimBrief Flight, Cross-Check Live ATIS, and Download for MSFS2024
> **Pilot:** "Fetch my latest SimBrief flight, cross-check the departure and arrival weather against live ATIS, and download both the MSFS2024 `.pln` and a `.txt` kneeboard sheet."

What happens under the hood:
1. `flight_dispatcher_agent` transfers to `simbrief_ops_agent` -> calls `get_latest_flight()` -> populates `session.state["last_ofp"]` and `data/flight_history.db`.
2. Transfers to `weather_briefing_agent` -> calls MCP `evaluate_flight_weather(...)` using the SimBrief METARs from `{last_ofp?}` -> compares against live NOAA METAR + FAA D-ATIS / VATSIM ATIS.
3. Transfers to `simbrief_ops_agent` -> calls `download_ofp_artifact("msfs_pln")` and `download_ofp_artifact("txt")` -> saves files to `./downloads/` and as ADK Session Artifacts.

### 2. Guided IFR Flight Creation (HITL + FAA 1-2-3 Rule)
> **Pilot:** "I want to fly from KORD to KSFO."
> **Agent:** Asks for IFR/VFR and aircraft type, checks live KORD/KSFO METAR/TAF/ATIS via MCP, applies FAA 1-2-3 rule (e.g. recommends `KOAK` alternate if KSFO ceilings < 2,000 ft), explains 45-min IFR reserve + 5% contingency, and generates a pre-filled SimBrief dispatch URL with a tracked `static_id`.
> **Pilot:** *(Clicks URL, hits **Generate Flight** in SimBrief)* "Done, I generated it!"
> **Agent:** Calls `get_flight_by_static_id()` using `pending_dispatch_static_id`, pulls the full OFP, and updates the SQLite log from `draft_url_created` to `fetched`.

### 3. Guided VFR Flight with VMC/IMC Guardrail
> **Pilot:** "Plan a VFR scenic flight from KSMO to KSBA in a C172."
> **Agent:** Checks live weather at KSMO & KSBA via MCP (falling back gracefully to METAR if no D-ATIS/VATSIM ATIS is active), warns if either field is IMC/MVFR, applies 30-min Day VFR reserve + `route=DCT` + 5,500 ft VFR altitude, and generates the pre-filled SimBrief VFR URL (`flightrules=v`).

### 4. Conversational Flight Editing & History Lookup
> **Pilot:** "Show my tracked flight history, then edit my latest flight to use KSJC as the alternate and add 1500 lbs of extra fuel."
> **Agent:** Calls `list_tracked_flights()`, then `build_edit_url(new_alternate="KSJC", added_fuel=1500)` returning both a pre-filled merged dispatch URL and SimBrief's direct `editflight=last` link.

---

## Running the Test Suite

All unit, MCP stdio protocol, and multi-agent ADK tests run **100% offline** with **zero API keys required**:

```bash
source .venv/bin/activate
pytest -v
```

What is tested:
- **Models & SQLite Storage** (`tests/test_models_and_storage.py`): ICAO validation, Pydantic constraints, draft -> fetched lifecycle, user filtering, cached OFP lookup.
- **Deterministic Aviation Planning** (`tests/test_planning.py`): VFR/MVFR/IFR/LIFR classification, FAA 1-2-3 rule edge cases, VFR-into-IMC blocker, headwind/crosswind 360° wraparound math, IFR/VFR reserve & `route=DCT` defaults, kneeboard `.txt` formatting.
- **SimBrief Client & URLs** (`tests/test_simbrief_client.py`): `userid` vs `username`, `{}` empty-dict quirks, single vs list alternates, MSFS2024 `mfs24`/`mfs` link resolution, pre-filled dispatch & edit URLs, error handling.
- **Weather & 3-Tier ATIS Client** (`tests/test_weather_client.py`): NOAA custom `User-Agent`, HTTP 204 handling, FAA D-ATIS -> VATSIM ATIS -> NOAA METAR fallback chain, SimBrief vs. live altimeter/wind discrepancy detection.
- **ADK SimBrief Tools** (`tests/test_simbrief_tools.py`): `ToolContext` state updates, local cache fallback, conversational edit merging, and PDF / MSFS `.pln` / TXT / full-TXT downloads + ADK artifact registration.
- **Real Stdio MCP Protocol Test** (`tests/test_mcp_server.py`): Spawns `aviation_weather_server.py` as a live subprocess and verifies ADK's `McpToolset` discovers all 6 MCP tools with valid Gemini function declarations.
- **Full ADK Multi-Agent Runner Tests** (`tests/test_adk_agents.py`): Exercises `AgentLoader` CLI discovery, `InMemoryRunner` + `FakeLlm` sub-agent transfers, callbacks, optional `{last_ofp?}` state templates, HITL create-and-fetch turns, and real `InMemoryArtifactService` persistence.

---

## Docker, Terraform IaC & Google Cloud Run Deployment

This repository supports **both** quick imperative Docker/CLI workflows **and** declarative **Terraform Infrastructure as Code (`terraform/`)** + **CI/CD pipelines (`.github/workflows/ci.yml` and `cloudbuild.yaml`)** to deploy the agent, bundled Aviation Weather MCP server, and **ADK Web UI** (`adk web`) to **Google Cloud Run**.

### What the Container Setup Handles for Cloud Run
- **Cloud Run `PORT` & Host Binding:** Listens on `0.0.0.0:${PORT:-8080}` with `--no-reload` (auto-reload is unsupported on Cloud Run).
- **Non-Root Security:** Runs as unprivileged user `appuser` with writable ephemeral storage under `/tmp/flight_planner`.
- **No Baked-In Secrets:** `.dockerignore` excludes `.env`, `.venv/`, `.git/`, `terraform/`, and local databases so API keys are injected strictly at runtime.
- **Clean Signal Handling:** `docker-entrypoint.sh` starts `adk web` with `exec` so Cloud Run's `SIGTERM` cleanly terminates both Uvicorn and any child stdio MCP subprocesses.
- **GCP Runtime Extras Built In:** Includes `google-cloud-storage` (for `ARTIFACT_SERVICE_URI=gs://...`) and `opentelemetry-exporter-gcp-trace` (for `ADK_TRACE_TO_CLOUD=true`).

### 1. Declarative Provisioning with Terraform (Recommended for GCP)

All GCP infrastructure is defined declaratively under [terraform/](terraform/README.md):
- **APIs** ([apis.tf](terraform/apis.tf)): Enables Cloud Run, Artifact Registry, Cloud Build, Secret Manager, Vertex AI, IAM, GCS, Logging, and Cloud Trace.
- **Least-Privilege IAM** ([iam.tf](terraform/iam.tf)): Dedicated runtime service account (`<service_name>-sa`) with scoped Vertex AI / Secret Manager / GCS / Logging permissions and no `allUsers` exposure by default.
- **Artifact Registry & Persistent ADK Artifacts** ([storage.tf](terraform/storage.tf)): Docker repository with image retention policies + private versioned GCS bucket (`uniform_bucket_level_access`, `public_access_prevention = "enforced"`) auto-wired to `ARTIFACT_SERVICE_URI`.
- **Secret Manager** ([secrets.tf](terraform/secrets.tf)): Provisions the secret container and secret-scoped IAM binding when `use_vertex_ai = false` (secret values are populated out-of-band so plaintext keys never enter Terraform state).
- **Cloud Run v2 Service** ([cloud_run.tf](terraform/cloud_run.tf)): Configures `session_affinity = true`, `/list-apps` startup & liveness probes, `startup_cpu_boost`, and environment/secret wiring.

```bash
# 1. Configure your target GCP project
cd terraform
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars -> set project_id = "your-gcp-project-id"

# 2. Bootstrap APIs & Artifact Registry
terraform init
terraform apply \
  -target=google_project_service.required \
  -target=google_artifact_registry_repository.app

# 3. Build & push the Docker container image to Artifact Registry
cd ..
gcloud auth configure-docker us-central1-docker.pkg.dev --quiet
docker build -t "us-central1-docker.pkg.dev/your-gcp-project-id/flightplanner/flightplanner-adk:latest" .
docker push "us-central1-docker.pkg.dev/your-gcp-project-id/flightplanner/flightplanner-adk:latest"

# 4. Apply the full Terraform stack (IAM, GCS artifacts bucket, Cloud Run service)
cd terraform
terraform plan
terraform apply

# 5. Open the authenticated ADK Web UI locally via Cloud Run proxy
$(terraform output -raw proxy_command)
```

See [terraform/README.md](terraform/README.md) for Secret Manager mode (`use_vertex_ai = false`), remote GCS state (`backend.hcl.example`), and `terraform destroy`.

### 2. CI/CD Pipelines Included

- **GitHub Actions ([.github/workflows/ci.yml](.github/workflows/ci.yml)):**
  - Runs on every PR and push to `main`: offline `pytest -v` harness, `docker build` verification, and `terraform fmt -check` + `terraform validate`.
  - Includes a keyless **Workload Identity Federation (WIF)** deployment job (`deploy-cloud-run`) that builds/pushes a SHA-tagged image to Artifact Registry and runs `terraform apply` automatically when triggered via `workflow_dispatch`.
- **Google Cloud Build ([cloudbuild.yaml](cloudbuild.yaml)):**
  - Native GCP pipeline that runs `pytest -v`, builds & pushes to Artifact Registry, and applies `terraform/` with the new image tag.

### 3. Build & Test Locally with Docker CLI

```bash
# Build the image
docker build -t flightplanner-adk .

# Run locally with the ADK Web UI on http://localhost:8080
docker run --rm -p 8080:8080 \
  --env-file .env \
  flightplanner-adk
```

Open `http://localhost:8080` and select **`flight_planner`**.

### 4. Quick Imperative Deploy to Cloud Run via `gcloud` CLI (Alternative)

First, enable the required GCP APIs:

```bash
export PROJECT_ID="your-gcp-project-id"
export REGION="us-central1"

gcloud config set project "${PROJECT_ID}"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com
```

#### Option A: Deploy Using Vertex AI (Recommended on GCP — No API Key Needed)

Using Vertex AI authenticates via the Cloud Run service account instead of managing a Gemini API key:

```bash
gcloud services enable aiplatform.googleapis.com

gcloud run deploy flightplanner-adk \
  --source . \
  --region "${REGION}" \
  --port 8080 \
  --memory 1Gi \
  --cpu 1 \
  --timeout 300 \
  --session-affinity \
  --max-instances 1 \
  --no-allow-unauthenticated \
  --set-env-vars "GOOGLE_GENAI_USE_ENTERPRISE=TRUE,GOOGLE_CLOUD_PROJECT=${PROJECT_ID},GOOGLE_CLOUD_LOCATION=${REGION}"
```

*(Ensure the Cloud Run runtime service account has the **Vertex AI User** role: `roles/aiplatform.user`.)*

#### Option B: Deploy Using a Google AI Studio `GOOGLE_API_KEY` via Secret Manager

Store your Gemini API key securely in Secret Manager instead of plain env vars:

```bash
# Store your API key once in Secret Manager
printf '%s' "YOUR_GEMINI_API_KEY" | gcloud secrets create gemini-api-key --data-file=-

# Deploy from source (Cloud Build builds the Dockerfile automatically)
gcloud run deploy flightplanner-adk \
  --source . \
  --region "${REGION}" \
  --port 8080 \
  --memory 1Gi \
  --cpu 1 \
  --timeout 300 \
  --session-affinity \
  --max-instances 1 \
  --no-allow-unauthenticated \
  --set-env-vars "GOOGLE_GENAI_USE_ENTERPRISE=FALSE" \
  --set-secrets "GOOGLE_API_KEY=gemini-api-key:latest"
```

*(Optionally add `,SIMBRIEF_USER_ID=123456` to `--set-env-vars`, or enter it in chat.)*

### 5. Access the Deployed ADK Web UI Securely

Because `adk web` is a developer UI without built-in authentication, we deploy with `--no-allow-unauthenticated` so random internet traffic cannot consume your Gemini quota. Access it securely from your workstation via Cloud Run's authenticated proxy:

```bash
gcloud run services proxy flightplanner-adk --region "${REGION}" --port 8080
```

Then open **http://localhost:8080** in Chrome! *(For team browser access without running a local proxy, enable **Identity-Aware Proxy (IAP)** on the Cloud Run service in the GCP Console.)*

> **Why `--session-affinity --max-instances 1`?** By default, ADK sessions and the SQLite flight history log live in the container's memory/`/tmp`. Pinning to 1 instance with session affinity keeps multi-turn chats consistent for personal use or classroom demos. To scale horizontally across multiple Cloud Run instances, pass `SESSION_SERVICE_URI` (e.g., Cloud SQL PostgreSQL) and `ARTIFACT_SERVICE_URI=gs://your-bucket`.

---

## Strategic Model Routing (Flash vs. Pro)

Rather than sending every turn to a single model, [flight_planner/model_routing.py](flight_planner/model_routing.py) pairs **static role-based tiering** with **dynamic per-request routing** (`ModelRoutingPlugin`):

| Agent / Task | Default Tier | Default Model (`env`) | Dynamic Adjustment (`ModelRoutingPlugin`) |
| :--- | :--- | :--- | :--- |
| **`flight_dispatcher_agent`** (Root Coordinator) | **Pro** (Reasoning) | `gemini-3.1-pro-preview` (`ADK_MODEL_PRO`) | **Downgrades → Flash** for simple single-intent lookups (*"What is KORD METAR?"*, *"Download my PDF"*, *"List my flights"*). Stays on **Pro** for multi-step IFR/VFR planning, regulatory synthesis, and trade-offs. |
| **`weather_briefing_agent`** (MCP Weather & ATIS) | **Flash** (Fast Tools) | `gemini-3.5-flash` (`ADK_MODEL_FLASH`) | **Escalates → Pro** for multi-airport hazardous weather / VFR-into-IMC / SIGMET safety trade-off analysis. |
| **`simbrief_ops_agent`** (SimBrief Operations) | **Flash** (Fast Tools) | `gemini-3.5-flash` (`ADK_MODEL_FLASH`) | Stays on **Flash** for fast structured API calls, URL construction, and PDF/TXT/`.pln` downloads. |

`ModelRoutingPlugin` runs **before** `ObservabilityPlugin` in `App.plugins`, updating `llm_request.model` in place, emitting a custom `flight_planner.routing.select_model` OpenTelemetry span + `"model.routed"` structured JSON log, and recording every decision in `temp:model_routing` session state.

---

## Context Compaction, Context Caching & Async Memory Consolidation

To keep long multi-turn dispatch sessions fast, cost-efficient, and stateful across sessions, [flight_planner/memory/](flight_planner/memory/) wires four complementary ADK memory mechanisms into `App`:

1. **Conversational History Compaction (`EventsCompactionConfig` + `FlightBriefingEventSummarizer`)**
   - Automatically compacts older turns every `ADK_COMPACTION_INTERVAL` invocations (default `5`) while keeping `ADK_COMPACTION_OVERLAP` recent invocations (`1`) for smooth continuity.
   - `FlightBriefingEventSummarizer` ([compaction.py](flight_planner/memory/compaction.py)) preserves aviation-critical facts (ICAO airports, flight rules, `static_id`, tool names) while scrubbing PII and emitting a custom `flight_planner.memory.compact_events` OpenTelemetry span. Supports both LLM-backed summarization (with automatic deterministic fallback) and fast zero-cost deterministic compaction.
2. **Gemini Context Caching (`ContextCacheConfig`)**
   - Configured on `App` (`min_tokens=2048`, `ttl_seconds=1800`, `cache_intervals=10`) to cache multi-agent system instructions and SimBrief/MCP tool declarations across turns.
3. **Long-Term Semantic Memory Recall (`preload_memory`, `load_memory`, & `get_pilot_memory_profile`)**
   - `flight_dispatcher_agent` uses ADK's built-in `preload_memory` and `load_memory` tools to recall prior sessions from the configured ADK `MemoryService` (`InMemoryMemoryService` locally, or Vertex AI Memory Bank `agentengine://...` via `MEMORY_SERVICE_URI` on Cloud Run), paired with `get_pilot_memory_profile` for structured preferences.
4. **Background / Async Memory Consolidation (`MemoryConsolidationPlugin`)**
   - Registered on `App` ([consolidation.py](flight_planner/memory/consolidation.py)), fires a non-blocking `asyncio.create_task(...)` in `after_run_callback` so memory consolidation never blocks user response latency.
   - Indexes PII-scrubbed turn events into ADK's `MemoryService` (`add_events_to_memory`), upserts consolidated pilot habits (preferred aircraft, frequent airports, IFR/VFR preference, weight units) into SQLite (`pilot_memory_profiles`), and cleanly drains all in-flight tasks in `close()` during graceful shutdown.

---

## Observability, Custom Tracing & Active PII Redaction

Production agent observability is built directly into [flight_planner/observability/](flight_planner/observability/) and registered app-wide via `ObservabilityPlugin` on `App`:

1. **Structured JSON Logging ([logging.py](flight_planner/observability/logging.py))**
   - Replaces plain text logs with single-line, **Google Cloud Logging–compatible JSON** (`timestamp`, `severity`, `service`, `logger`, `event`, `message`, `fields`) written to `sys.stderr` (safe for both Cloud Run and stdio MCP).
   - Automatically correlates every log record with the active OpenTelemetry span (`trace_id`, `span_id`, `logging.googleapis.com/trace`, `logging.googleapis.com/spanId`) so Cloud Logging and Cloud Trace link natively in the GCP Console.
2. **Custom OpenTelemetry Span Instrumentation ([tracing.py](flight_planner/observability/tracing.py), [plugin.py](flight_planner/observability/plugin.py))**
   - In addition to ADK's built-in telemetry, custom hierarchical spans instrument every layer with latency (`flight_planner.duration_ms`), token usage, intent-vs-outcome metadata, and error recording:
     - `flight_planner.agent.<agent_name>` → `flight_planner.llm.call` and `flight_planner.tool.<tool_name>`
     - `flight_planner.simbrief.fetch_ofp` / `flight_planner.simbrief.download_artifact`
     - `flight_planner.weather.get_metar` / `get_atis` (with `atis.resolved_source`) / `evaluate_flight`
     - `flight_planner.planning.compute_assumptions` and `flight_planner.mcp.<tool_name>`
   - Exports to Google Cloud Trace automatically when `ADK_TRACE_TO_CLOUD=true` (enabled by default in Terraform).
3. **Active Defense-in-Depth PII & Secret Redaction ([redaction.py](flight_planner/observability/redaction.py))**
   - **Active ingress & prompt guard (`on_user_message_callback` + `before_model_callback`)**: Actively scrubs emails, US SSNs, Luhn-validated credit card numbers, phone numbers, IPv4 addresses, API keys / Bearer tokens, and URL query credentials from user messages and outbound LLM requests (emitting a `security.pii_redacted` JSON audit log and `security.pii_redacted=true` span attribute).
   - **Log, trace, and audit-state scrubbing**: All structured JSON log messages/fields, OTel span attributes, and `temp:tool_audit` entries are scrubbed automatically; pilot identifiers (`simbrief_id`, `userid`) are deterministically pseudonymized (`[REDACTED_PILOT:<sha256-prefix>]`) for safe cross-trace correlation without leaking raw IDs.
   - **Aviation-safe**: Preserves ICAO codes (`KORD`), VHF frequencies (`128.075`), METAR timestamps (`221851Z`), flight levels (`FL360`), and SimBrief route strings without false positives.

---

## Practical Gotchas & Design Notes

- **Why Human-in-the-Loop for SimBrief Create/Edit?** SimBrief deliberately prohibits headless server-side OFP generation to enforce Navigraph AIRAC licensing. Pre-filled `dispatch.simbrief.com/options/custom?...` links require zero developer keys and turn that constraint into a clean HITL teaching pattern.
- **D-ATIS Geographic Coverage:** `datis.clowd.io` covers major US FAA D-ATIS airports. For international or GA fields, the weather MCP server automatically falls back to live VATSIM ATIS (`data.vatsim.net`) and then live NOAA METARs (`aviationweather.gov`).
- **SimBrief JSON Empty-Object Quirk:** SimBrief's XML-to-JSON converter serializes empty XML tags as `{}` instead of `""`. The parser in `flight_planner/services/simbrief_client.py` safely coerces `{}` values so live OFPs never trigger type errors.
- **Stdio MCP Server Logging:** When writing a Python MCP server using `stdio`, never call `print()` or log to `stdout` — `stdout` is strictly reserved for JSON-RPC frames. `aviation_weather_server.py` routes all logs to `sys.stderr`.
