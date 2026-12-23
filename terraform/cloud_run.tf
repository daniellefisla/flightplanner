# Declarative Cloud Run v2 Service hosting the Google ADK agent, bundled MCP server, and ADK Web UI.

resource "google_cloud_run_v2_service" "flightplanner" {
  name                = var.service_name
  location            = var.region
  project             = var.project_id
  ingress             = var.ingress
  deletion_protection = var.deletion_protection
  labels              = local.common_labels

  template {
    service_account                  = google_service_account.runtime.email
    session_affinity                 = var.session_affinity
    timeout                          = "${var.request_timeout_seconds}s"
    max_instance_request_concurrency = var.max_concurrency

    scaling {
      min_instance_count = var.min_instances
      max_instance_count = var.max_instances
    }

    containers {
      image = local.effective_container_image

      ports {
        name           = "http1"
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = var.cpu
          memory = var.memory
        }
        cpu_idle          = var.cpu_idle
        startup_cpu_boost = true
      }

      # Health probes hit ADK's lightweight `/list-apps` endpoint (returns HTTP 200 ["flight_planner"])
      startup_probe {
        initial_delay_seconds = 5
        timeout_seconds       = 5
        period_seconds        = 10
        failure_threshold     = 6

        http_get {
          path = "/list-apps"
          port = 8080
        }
      }

      liveness_probe {
        initial_delay_seconds = 15
        timeout_seconds       = 5
        period_seconds        = 30
        failure_threshold     = 3

        http_get {
          path = "/list-apps"
          port = 8080
        }
      }

      env {
        name  = "GOOGLE_GENAI_USE_ENTERPRISE"
        value = var.use_vertex_ai ? "TRUE" : "FALSE"
      }

      env {
        name  = "ADK_LOG_LEVEL"
        value = var.adk_log_level
      }

      env {
        name  = "ADK_TRACE_TO_CLOUD"
        value = var.enable_cloud_trace ? "true" : "false"
      }

      env {
        name  = "PII_REDACT_LLM_INPUTS"
        value = var.enable_pii_redaction ? "true" : "false"
      }

      env {
        name  = "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"
        value = var.otel_capture_message_content
      }

      # Vertex AI project & location (when use_vertex_ai = true)
      dynamic "env" {
        for_each = var.use_vertex_ai ? [1] : []
        content {
          name  = "GOOGLE_CLOUD_PROJECT"
          value = var.project_id
        }
      }

      dynamic "env" {
        for_each = var.use_vertex_ai ? [1] : []
        content {
          name  = "GOOGLE_CLOUD_LOCATION"
          value = var.region
        }
      }

      # Secret Manager mount for GOOGLE_API_KEY (when use_vertex_ai = false)
      dynamic "env" {
        for_each = var.use_vertex_ai ? [] : [1]
        content {
          name = "GOOGLE_API_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.gemini_api_key[0].secret_id
              version = var.gemini_api_key_secret_version
            }
          }
        }
      }

      dynamic "env" {
        for_each = trimspace(var.adk_model) != "" ? [1] : []
        content {
          name  = "ADK_MODEL"
          value = trimspace(var.adk_model)
        }
      }

      env {
        name  = "ADK_MODEL_PRO"
        value = var.adk_model_pro
      }

      env {
        name  = "ADK_MODEL_FLASH"
        value = var.adk_model_flash
      }

      env {
        name  = "ADK_DYNAMIC_MODEL_ROUTING"
        value = var.enable_dynamic_model_routing ? "true" : "false"
      }

      dynamic "env" {
        for_each = trimspace(var.simbrief_user_id) != "" ? [1] : []
        content {
          name  = "SIMBRIEF_USER_ID"
          value = trimspace(var.simbrief_user_id)
        }
      }

      dynamic "env" {
        for_each = trimspace(var.session_service_uri) != "" ? [1] : []
        content {
          name  = "SESSION_SERVICE_URI"
          value = trimspace(var.session_service_uri)
        }
      }

      dynamic "env" {
        for_each = local.effective_artifact_service_uri != "" ? [1] : []
        content {
          name  = "ARTIFACT_SERVICE_URI"
          value = local.effective_artifact_service_uri
        }
      }

      dynamic "env" {
        for_each = trimspace(var.memory_service_uri) != "" ? [1] : []
        content {
          name  = "MEMORY_SERVICE_URI"
          value = trimspace(var.memory_service_uri)
        }
      }

      env {
        name  = "ADK_COMPACTION_INTERVAL"
        value = tostring(var.adk_compaction_interval)
      }

      env {
        name  = "ADK_COMPACTION_OVERLAP"
        value = tostring(var.adk_compaction_overlap)
      }

      env {
        name  = "ADK_CONTEXT_CACHE_ENABLED"
        value = var.adk_context_cache_enabled ? "true" : "false"
      }

      dynamic "env" {
        for_each = trimspace(var.allow_origins) != "" ? [1] : []
        content {
          name  = "ALLOW_ORIGINS"
          value = trimspace(var.allow_origins)
        }
      }
    }
  }

  traffic {
    type    = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
    percent = 100
  }

  depends_on = [
    google_project_service.required,
    google_artifact_registry_repository.app,
    google_project_iam_member.runtime_log_writer,
    google_project_iam_member.runtime_trace_agent,
    google_project_iam_member.runtime_vertex_ai,
    google_storage_bucket_iam_member.runtime_artifacts_admin,
    google_secret_manager_secret_iam_member.runtime_secret_accessor,
  ]
}
