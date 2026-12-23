
OBJECTIVE:
I am thinking of creating a python code as a teaching project for using google agents and ADK.
I am a flight sim fan, MSFS2024, i was thinking of creating and agent that is able to connect to simbrief using my simbrief ID, then peform some operations such as view flights, download a flight as a PDF or some other format such as txt, edit a flight, and finally create a flight where the agent asks for source and destiantion airports, then if it is a IFR or VFR, and other questions, makes some assumptions about alternates and fuel reserves, everything needed to make a basic simbrief flight, is this feasible? Does sombrief have and API or an MCP server? do feasibility analysis of this. Ideallly, I would want to use sub agents for weather plannning, maybe I can confirm ATIS data with live weather MCP servers, etc.


Searched SimBrief API documentation dispatch generate OFP flight plan endpoint authentication
Searched SimBrief API create flight plan headless vs popup window edit flight history
Searched SimBrief MCP server github model context protocol
Searched aviation weather METAR TAF ATIS MCP server API aviationweather.gov D-ATIS
Searched SimBrief API list all flights history endpoint xml.fetcher.php multiple flights
Searched SimBrief xml.fetcher.php json files pdf download fms_downloads msfs pln link
Searched "dispatch.simbrief.com/options/custom" OR "newflight=1" SimBrief URL parameters VFR IFR
Searched "datis.clowd.io" OR VATSIM ATIS API free D-ATIS endpoint aviation
Searched SimBrief xml.fetcher.php json structure "files" "pdf" "directory" "fms_downloads" "mfs" "plan_html"
Searched "dispatch.simbrief.com/options/custom" parameters "resvrule" OR "altn" OR "contpct" OR "fuel" auto generate
Searched google adk python McpToolset sub_agents multi-agent documentation
Searched "datis.clowd.io/api" json endpoint format

### Verdict: **Highly Feasible — With One Key Architectural Caveat**

This is an **excellent** teaching project for Google ADK. It naturally exercises multi-agent delegation (`sub_agents`), MCP integration (`McpToolset`), structured tool calling, file/artifact downloads, and **Human-in-the-Loop (HITL)** design.

The single biggest constraint to plan around upfront is **SimBrief’s write model**: SimBrief makes *reading* and *downloading* flight plans completely open via your Pilot ID, but it **does not allow headless, backend-only creation or editing** of flight plans without a logged-in browser session. Turning that constraint into an explicit **HITL confirmation step** actually makes the ADK teaching story stronger.

---

### 1. Feature-by-Feature Feasibility

| Requested Feature | Feasibility | How It Works (and Caveats) |
| :--- | :--- | :--- |
| **Connect via SimBrief ID & view latest flight** | **Fully Feasible** (Public, no API key) | `GET https://www.simbrief.com/api/xml.fetcher.php?userid={ID}&json=1` returns the full Operational Flight Plan (OFP) in JSON: route, navlog, fuel, weights, weather, alternates, and download links. |
| **View multiple / past flights** | **Workaround Needed** | `xml.fetcher.php` only returns the **latest** OFP (or one specific flight if you pass `&static_id=...`). Listing full account history requires **Navigraph OAuth2** + developer API approval. **Teaching workaround:** maintain a lightweight local SQLite/JSON flight log in your agent recording every `static_id` / `ofp_id` you generate or fetch. |
| **Download as PDF, TXT, or MSFS `.pln`** | **Fully Feasible** | The OFP JSON exposes direct URLs: `files.pdf.link` (full OFP PDF), `files.plan_html.link` (briefing HTML), and `fms_downloads.directory` + `fms_downloads.mfs.link` (ready-to-load MSFS `.pln`). For `.txt`, your tool can strip/format the OFP text or generate a custom kneeboard briefing from the JSON. |
| **Create a flight (Q&A + IFR/VFR + alternates/reserves)** | **Feasible via HITL** (Not headless) | SimBrief intentionally blocks headless server-to-server flight generation (to enforce Navigraph account/AIRAC licensing). Instead, your agent builds a **pre-filled custom dispatch URL** (`https://dispatch.simbrief.com/options/custom?...`) with `orig`, `dest`, `type`, `flightrules` (`i` or `v`), `altn`, `resvrule` (`auto`, `45`, `faa`, etc.), `contpct`, `addedfuel`, `route`, `alt`, and `static_id`. You click the link to confirm & hit **Generate** in SimBrief, then the agent fetches the resulting OFP. |
| **Edit an existing flight** | **Feasible via HITL** (Not headless) | No PATCH/PUT endpoint exists. Either open `https://www.simbrief.com/system/dispatch.php?editflight=last&static_id={id}` in the browser, or have the agent read the current OFP JSON, apply your edits conversationally, and emit a newly pre-filled `dispatch.simbrief.com/options/custom?...` URL. |
| **Weather sub-agent + Live ATIS verification** | **Fully Feasible** (Free, no keys) | Official NOAA/NWS `aviationweather.gov` API (METAR, TAF, PIREP, SIGMET) + real-world FAA D-ATIS (`datis.clowd.io/api/{ICAO}`) + VATSIM live ATIS (`data.vatsim.net/v3/afv-atis-data.json`). |

> **Avoid headless scraping:** Trying to automate SimBrief login/generation via Playwright/Selenium is fragile (Navigraph OAuth + Cloudflare) and a poor pattern for a teaching repo. The pre-filled URL + HITL pattern is officially supported and requires zero developer keys.

---

### 2. APIs & MCP Servers Landscape

#### SimBrief
* **Official API:**
  * **Read:** Public `xml.fetcher.php?userid={ID}&json=1` (no auth/key required).
  * **Write (No API key):** Pre-filled dispatch URLs at `https://dispatch.simbrief.com/options/custom?...` (supports `flightrules=i|v`, `altn`, `resvrule`, `contpct`, `addedfuel`, `route`, `static_id`, etc.).
  * **Write (Official VA/App API Kit):** Requires requesting a developer key from Navigraph; even then, it still opens a browser popup window for user login/generation rather than running headlessly.
* **MCP Servers:** There is **no official Navigraph/SimBrief MCP server**. Community open-source MCP servers exist (e.g., `Emanuele94/SimBrief-MCPServer` in Python, and TypeScript/Cloudflare Workers variants like `leonchike-simbrief-mcp`), which are **read-only wrappers** around `xml.fetcher.php`.
  * *Teaching tip:* Building your own small Python MCP server (e.g., with `fastmcp`) or wrapping SimBrief as ADK Python tools lets you support both reading *and* generating pre-filled create/edit URLs + downloading PDF/TXT/`.pln`.

#### Live Weather & ATIS
* **NOAA Aviation Weather Center API (Free, no key):**
  * `https://aviationweather.gov/api/data/metar?ids=KJFK&format=json`
  * `https://aviationweather.gov/api/data/taf?ids=KJFK&format=json`
  * Also supports PIREPs, SIGMETs, G-AIRMETs, and airport metadata. *(Set a custom `User-Agent` header; rate limit is ~100 req/min.)*
* **Real-World D-ATIS (Free, US major airports):**
  * `https://datis.clowd.io/api/{ICAO}` returns JSON with `airport`, `type` (`combined`/`arrival`/`departure`), phonetic `code`, and full `datis` text sourced from FAA SWIM.
* **VATSIM Network ATIS (Free, global when ATC is online):**
  * `https://data.vatsim.net/v3/afv-atis-data.json` returns all active VATSIM ATIS broadcasts (refreshed ~every 15s).
* **Weather MCP Servers:** Several community MCP servers wrap `aviationweather.gov` (e.g., `aviation-weather-mcp-server`). Connecting one to a sub-agent via ADK’s `McpToolset` (`pip install "google-adk[mcp]"`) is a great way to demonstrate consuming a third-party MCP server alongside custom Python tools.

---

### 3. Recommended Google ADK Teaching Architecture

This project maps cleanly to a **Coordinator + Specialist Sub-Agents** pattern in ADK:

1. **Root Coordinator (`flight_dispatcher_agent`)**
   * Owns the user conversation, gathers missing parameters (origin, destination, aircraft, IFR/VFR), applies planning assumptions (e.g., FAA 1-2-3 rule for IFR alternates, 30 vs. 45 min reserve fuel), and orchestrates handoffs.
2. **Weather & ATIS Sub-Agent (`weather_briefing_agent`)**
   * Attached to an **Aviation Weather + ATIS MCP Server** via `McpToolset`.
   * Pulls live METAR/TAF (`aviationweather.gov`) and D-ATIS (`datis.clowd.io` or VATSIM), cross-checks SimBrief’s bundled weather against live ATIS/METAR, evaluates VMC vs. IMC (important if the user asked for VFR!), and recommends runway/alternate choices.
3. **SimBrief Operations Sub-Agent (`simbrief_ops_agent`)**
   * Custom Python tools (or your own local MCP server):
     * `get_latest_flight(userid)` / `get_flight_by_static_id(userid, static_id)`
     * `list_tracked_flights()` (from local SQLite/JSON history)
     * `build_dispatch_url(...)` (returns the pre-filled `dispatch.simbrief.com/options/custom?...` link + opens/displays it for HITL confirmation)
     * `build_edit_url(static_id)`
     * `download_ofp_artifact(format="pdf"|"txt"|"msfs_pln")` (downloads PDF or `.pln`, or renders a clean `.txt` kneeboard sheet).

---

### 4. Practical Gotchas to Keep in Mind

* **D-ATIS Geographic Coverage:** `datis.clowd.io` covers major **US** FAA D-ATIS airports. For international or smaller GA airports, your weather sub-agent should gracefully fall back to VATSIM ATIS (if online) or `aviationweather.gov` METAR/TAF.
* **VFR in SimBrief:** SimBrief supports `flightrules=v` and GA airframes (like `C172`), though its routing engine is primarily IFR/airliner-oriented. For VFR flights, passing `route=DCT` (or simple VOR/waypoint strings) works best.
* **Safety Disclaimer:** Include a clear note in the agent’s instructions/output that this tool is strictly for flight simulation (MSFS2024) and never for real-world flight planning.

---

If you'd like to move forward in this workspace (`simbrief_agent_prototype`), I can help design the exact ADK project layout and scaffold a working prototype—just let me know whether you want to:
1. Build a **custom Python MCP server** for weather/ATIS (great for teaching MCP server + client together) or connect to an existing one, and
2. Target **standalone open-source ADK (`google-adk`)** so it's portable as a teaching repo outside Google.


