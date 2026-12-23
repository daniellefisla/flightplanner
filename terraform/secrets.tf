# Secret Manager resource for GOOGLE_API_KEY (used only when use_vertex_ai = false).
#
# SECURITY BEST PRACTICE:
# Terraform provisions the secret container and least-privilege IAM binding,
# but deliberately does NOT create a `google_secret_manager_secret_version`
# resource so secret material is NEVER stored in Terraform state files.
# Populate the secret value out-of-band before deploying:
#   printf '%s' "YOUR_KEY" | gcloud secrets versions add <secret_id> --data-file=-

resource "google_secret_manager_secret" "gemini_api_key" {
  count = var.use_vertex_ai ? 0 : 1

  project   = var.project_id
  secret_id = var.gemini_api_key_secret_id
  labels    = local.common_labels

  replication {
    auto {}
  }

  depends_on = [google_project_service.required]
}

resource "google_secret_manager_secret_iam_member" "runtime_secret_accessor" {
  count = var.use_vertex_ai ? 0 : 1

  project   = var.project_id
  secret_id = google_secret_manager_secret.gemini_api_key[0].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}
