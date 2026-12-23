# Artifact Registry Docker repository and optional GCS bucket for ADK Session Artifacts.

resource "google_artifact_registry_repository" "app" {
  project       = var.project_id
  location      = var.region
  repository_id = var.artifact_registry_repo_id
  description   = "Container images for the MSFS2024 SimBrief & Aviation Weather ADK agent."
  format        = "DOCKER"
  labels        = local.common_labels

  cleanup_policies {
    id     = "keep-recent-versions"
    action = "KEEP"

    most_recent_versions {
      keep_count = 10
    }
  }

  cleanup_policies {
    id     = "delete-old-untagged"
    action = "DELETE"

    condition {
      tag_state  = "UNTAGGED"
      older_than = "1209600s" # 14 days
    }
  }

  depends_on = [google_project_service.required]
}

resource "google_storage_bucket" "adk_artifacts" {
  count = var.enable_gcs_artifacts ? 1 : 0

  project                     = var.project_id
  name                        = trimspace(var.artifacts_bucket_name) != "" ? trimspace(var.artifacts_bucket_name) : "${var.project_id}-${var.service_name}-artifacts"
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = var.artifacts_bucket_force_destroy
  labels                      = local.common_labels

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      age = 90
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.required]
}
