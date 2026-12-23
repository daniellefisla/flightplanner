# Dedicated least-privilege runtime Service Account and IAM bindings.

resource "google_service_account" "runtime" {
  project      = var.project_id
  account_id   = "${var.service_name}-sa"
  display_name = "Flight Planner ADK Cloud Run Runtime SA"
  description  = "Least-privilege runtime identity for the MSFS2024 ADK Flight Planner on Cloud Run."

  depends_on = [google_project_service.required]
}

# Allow structured logs to be written to Cloud Logging
resource "google_project_iam_member" "runtime_log_writer" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

# Allow trace spans to be exported when ADK_TRACE_TO_CLOUD is enabled
resource "google_project_iam_member" "runtime_trace_agent" {
  project = var.project_id
  role    = "roles/cloudtrace.agent"
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

# Grant Vertex AI inference permission when using keyless GCP authentication
resource "google_project_iam_member" "runtime_vertex_ai" {
  count = var.use_vertex_ai ? 1 : 0

  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

# Grant object access scoped ONLY to the dedicated ADK artifacts bucket
resource "google_storage_bucket_iam_member" "runtime_artifacts_admin" {
  count = var.enable_gcs_artifacts ? 1 : 0

  bucket = google_storage_bucket.adk_artifacts[0].name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.runtime.email}"
}

# Explicitly grant Cloud Run invoker access only to named principals (never unauthenticated by default)
resource "google_cloud_run_v2_service_iam_member" "invokers" {
  for_each = toset(var.invoker_members)

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.flightplanner.name
  role     = "roles/run.invoker"
  member   = each.value
}
