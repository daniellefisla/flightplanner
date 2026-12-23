terraform {
  required_version = ">= 1.6.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }

  # Optional: Uncomment for team/CI remote state in Google Cloud Storage,
  # then initialize with `terraform init -backend-config=backend.hcl`.
  # backend "gcs" {}
}

provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  common_labels = merge(
    {
      app        = "flightplanner-adk"
      managed-by = "terraform"
      env        = var.environment
    },
    var.labels,
  )

  effective_container_image = (
    trimspace(var.container_image) != ""
    ? trimspace(var.container_image)
    : "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.app.repository_id}/${var.service_name}:latest"
  )

  effective_artifact_service_uri = (
    trimspace(var.artifact_service_uri) != ""
    ? trimspace(var.artifact_service_uri)
    : (var.enable_gcs_artifacts ? "gs://${google_storage_bucket.adk_artifacts[0].name}" : "")
  )
}
