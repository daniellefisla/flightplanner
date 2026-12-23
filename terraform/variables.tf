variable "project_id" {
  description = "Target Google Cloud Project ID where all resources will be provisioned."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid GCP project ID (6-30 lowercase letters, digits, or hyphens)."
  }
}

variable "region" {
  description = "Google Cloud region for Cloud Run, Artifact Registry, Vertex AI, and GCS."
  type        = string
  default     = "us-central1"
}

variable "environment" {
  description = "Deployment environment label (e.g., dev, staging, prod)."
  type        = string
  default     = "dev"
}

variable "service_name" {
  description = "Cloud Run service name (also used to derive the dedicated runtime service account ID)."
  type        = string
  default     = "flightplanner-adk"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,24}$", var.service_name))
    error_message = "service_name must be 2-25 lowercase letters, digits, or hyphens starting with a letter."
  }
}

variable "artifact_registry_repo_id" {
  description = "Artifact Registry Docker repository ID."
  type        = string
  default     = "flightplanner"
}

variable "container_image" {
  description = "Full container image URI to deploy (e.g., us-central1-docker.pkg.dev/PROJECT/flightplanner/flightplanner-adk:sha). Defaults to the Artifact Registry repo `:latest` tag."
  type        = string
  default     = ""
}

# ---------------------------------------------------------------------------
# Model Authentication: Vertex AI (default, keyless IAM) vs. AI Studio Secret
# ---------------------------------------------------------------------------

variable "use_vertex_ai" {
  description = "When true, authenticates Gemini calls via Vertex AI using the Cloud Run runtime service account (no API key required). When false, mounts GOOGLE_API_KEY from GCP Secret Manager."
  type        = bool
  default     = true
}

variable "gemini_api_key_secret_id" {
  description = "Secret Manager secret ID storing GOOGLE_API_KEY when use_vertex_ai = false."
  type        = string
  default     = "flightplanner-gemini-api-key"
}

variable "gemini_api_key_secret_version" {
  description = "Secret Manager version to mount into Cloud Run when use_vertex_ai = false."
  type        = string
  default     = "latest"
}

variable "adk_model" {
  description = "Optional single-model override (ADK_MODEL). Prefer adk_model_pro / adk_model_flash for strategic Flash vs. Pro routing."
  type        = string
  default     = ""
}

variable "adk_model_pro" {
  description = "Reasoning / Pro-tier Gemini model for complex flight planning orchestration and safety escalations (ADK_MODEL_PRO)."
  type        = string
  default     = "gemini-3.1-pro-preview"
}

variable "adk_model_flash" {
  description = "Fast / Flash-tier Gemini model for specialist tool execution and simple lookups (ADK_MODEL_FLASH)."
  type        = string
  default     = "gemini-3.5-flash"
}

variable "enable_dynamic_model_routing" {
  description = "Enable dynamic per-request Flash/Pro model routing via ModelRoutingPlugin (ADK_DYNAMIC_MODEL_ROUTING)."
  type        = bool
  default     = true
}

variable "simbrief_user_id" {
  description = "Optional default SimBrief numeric Pilot ID or username (can also be supplied in chat)."
  type        = string
  default     = ""
}

# ---------------------------------------------------------------------------
# Cloud Run Scaling, Networking & Observability
# ---------------------------------------------------------------------------

variable "cpu" {
  description = "vCPU limit per Cloud Run container instance."
  type        = string
  default     = "1"
}

variable "memory" {
  description = "Memory limit per Cloud Run container instance."
  type        = string
  default     = "1Gi"
}

variable "cpu_idle" {
  description = "Allow Cloud Run to throttle CPU when no requests are active (reduces cost)."
  type        = bool
  default     = true
}

variable "min_instances" {
  description = "Minimum Cloud Run instances (0 scales to zero when idle)."
  type        = number
  default     = 0
}

variable "max_instances" {
  description = "Maximum Cloud Run instances (keep 1 when using in-memory ADK sessions)."
  type        = number
  default     = 1
}

variable "max_concurrency" {
  description = "Maximum concurrent requests per Cloud Run container instance."
  type        = number
  default     = 20
}

variable "request_timeout_seconds" {
  description = "Cloud Run request timeout in seconds (higher timeout supports multi-step LLM + MCP turns)."
  type        = number
  default     = 300
}

variable "session_affinity" {
  description = "Enable Cloud Run session affinity so multi-turn ADK Web UI chats stick to the same instance."
  type        = bool
  default     = true
}

variable "ingress" {
  description = "Cloud Run ingress policy (INGRESS_TRAFFIC_ALL, INGRESS_TRAFFIC_INTERNAL_ONLY, or INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER)."
  type        = string
  default     = "INGRESS_TRAFFIC_ALL"

  validation {
    condition = contains(
      [
        "INGRESS_TRAFFIC_ALL",
        "INGRESS_TRAFFIC_INTERNAL_ONLY",
        "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER",
      ],
      var.ingress,
    )
    error_message = "ingress must be a valid Cloud Run v2 ingress enum value."
  }
}

variable "invoker_members" {
  description = "IAM principals granted roles/run.invoker on the Cloud Run service (e.g., [\"user:pilot@example.com\"]). Leave empty to require project IAM roles or `gcloud run services proxy`."
  type        = list(string)
  default     = []
}

variable "allow_origins" {
  description = "Optional CORS allow-origin value passed to `adk web --allow_origins`."
  type        = string
  default     = ""
}

variable "adk_log_level" {
  description = "ADK server log level (debug, info, warning, error, critical)."
  type        = string
  default     = "info"
}

variable "enable_cloud_trace" {
  description = "Enable ADK & custom OpenTelemetry Cloud Trace telemetry (`--trace_to_cloud`)."
  type        = bool
  default     = true
}

variable "enable_pii_redaction" {
  description = "Actively redact PII and secrets from user messages, LLM requests, structured JSON logs, and OpenTelemetry spans."
  type        = bool
  default     = true
}

variable "otel_capture_message_content" {
  description = "OpenTelemetry GenAI content capture privacy mode ('NO_CONTENT', 'false', or 'true'). Defaults to 'NO_CONTENT' for privacy-by-default."
  type        = string
  default     = "NO_CONTENT"

  validation {
    condition     = contains(["NO_CONTENT", "false", "true"], var.otel_capture_message_content)
    error_message = "otel_capture_message_content must be 'NO_CONTENT', 'false', or 'true'."
  }
}

# ---------------------------------------------------------------------------
# Optional Persistent ADK Session & Artifact Backends
# ---------------------------------------------------------------------------

variable "enable_gcs_artifacts" {
  description = "Provision a private GCS bucket and automatically wire ARTIFACT_SERVICE_URI to store downloaded PDF/TXT/.pln ADK artifacts persistently."
  type        = bool
  default     = true
}

variable "artifacts_bucket_name" {
  description = "Optional globally unique GCS bucket name for ADK artifacts. Defaults to `<project_id>-<service_name>-artifacts`."
  type        = string
  default     = ""
}

variable "artifacts_bucket_force_destroy" {
  description = "Allow `terraform destroy` to delete the artifacts bucket even if it contains objects."
  type        = bool
  default     = false
}

variable "session_service_uri" {
  description = "Optional ADK session service URI (e.g., Cloud SQL PostgreSQL or `agentengine://...`). Leave blank for in-memory sessions."
  type        = string
  default     = ""
}

variable "artifact_service_uri" {
  description = "Optional explicit ADK artifact service URI override. Leave blank to auto-wire the provisioned GCS bucket when enable_gcs_artifacts = true."
  type        = string
  default     = ""
}

variable "memory_service_uri" {
  description = "Optional ADK long-term memory backend URI (e.g., Vertex AI Memory Bank `agentengine://...` or `sqlite:///...`). Leave blank for in-memory service."
  type        = string
  default     = ""
}

variable "adk_compaction_interval" {
  description = "Number of invocations between sliding-window conversational history compactions."
  type        = number
  default     = 5
}

variable "adk_compaction_overlap" {
  description = "Number of overlapping invocations retained across consecutive compacted summaries."
  type        = number
  default     = 1
}

variable "adk_context_cache_enabled" {
  description = "Enable Gemini context caching for system instructions and tool/MCP schemas."
  type        = bool
  default     = true
}

variable "deletion_protection" {
  description = "Enable deletion protection on the Cloud Run v2 service (set true for production)."
  type        = bool
  default     = false
}

variable "labels" {
  description = "Additional GCP labels merged onto all provisioned resources."
  type        = map(string)
  default     = {}
}
