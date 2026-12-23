output "service_name" {
  description = "Deployed Cloud Run v2 service name."
  value       = google_cloud_run_v2_service.flightplanner.name
}

output "service_url" {
  description = "HTTPS URL of the deployed Cloud Run service (authenticated by default)."
  value       = google_cloud_run_v2_service.flightplanner.uri
}

output "artifact_registry_repository" {
  description = "Full Artifact Registry Docker repository path for pushing images."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.app.repository_id}"
}

output "container_image" {
  description = "Container image URI deployed to Cloud Run."
  value       = local.effective_container_image
}

output "runtime_service_account_email" {
  description = "Dedicated least-privilege runtime service account email."
  value       = google_service_account.runtime.email
}

output "artifacts_bucket_name" {
  description = "GCS bucket storing ADK PDF/TXT/.pln session artifacts (null if disabled)."
  value       = var.enable_gcs_artifacts ? google_storage_bucket.adk_artifacts[0].name : null
}

output "gemini_api_key_secret_id" {
  description = "Secret Manager secret ID for GOOGLE_API_KEY (null when use_vertex_ai = true)."
  value       = var.use_vertex_ai ? null : google_secret_manager_secret.gemini_api_key[0].secret_id
}

output "proxy_command" {
  description = "Authenticated local proxy command to open the ADK Web UI in your browser."
  value       = "gcloud run services proxy ${google_cloud_run_v2_service.flightplanner.name} --project=${var.project_id} --region=${var.region} --port=8080"
}
