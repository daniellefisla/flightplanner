# Terraform IaC — GCP Cloud Run Deployment

Declarative Infrastructure as Code for provisioning and deploying the **MSFS2024 SimBrief & Aviation Weather Google ADK Flight Planner** (including the bundled Aviation Weather MCP server and the **ADK Web UI**) into any specified Google Cloud project.

## Resources Provisioned

| File | GCP Resources |
| :--- | :--- |
| `apis.tf` | Enables `run`, `artifactregistry`, `cloudbuild`, `secretmanager`, `aiplatform`, `iam`, `storage`, `logging`, and `cloudtrace` APIs. |
| `iam.tf` | Dedicated least-privilege runtime service account (`<service_name>-sa`) + IAM roles (`logging.logWriter`, `cloudtrace.agent`, `aiplatform.user` for Vertex AI, bucket-scoped `storage.objectAdmin`, optional `run.invoker`). |
| `storage.tf` | Artifact Registry Docker repository (with retention cleanup policies) + private GCS bucket for persistent ADK Session Artifacts (`uniform_bucket_level_access`, `public_access_prevention = "enforced"`, versioning, 90-day lifecycle). |
| `secrets.tf` | Secret Manager container + secret-scoped `secretAccessor` IAM binding for `GOOGLE_API_KEY` when `use_vertex_ai = false` (secret value is added out-of-band so plaintext keys never enter Terraform state). |
| `cloud_run.tf` | Cloud Run v2 Service with `session_affinity = true`, `/list-apps` startup & liveness probes, `startup_cpu_boost`, non-root container on port 8080, and IAM-authenticated access by default. |

## Prerequisites

- [Terraform](https://developer.hashicorp.com/terraform/install) `>= 1.6`
- [Google Cloud CLI (`gcloud`)](https://cloud.google.com/sdk/docs/install) authenticated (`gcloud auth application-default login`)
- Docker (or Cloud Build via `gcloud builds submit`)

## Step-by-Step Deployment into Any GCP Project

### 1. Configure Variables

```bash
cd terraform
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars and set `project_id = "your-gcp-project-id"`
```

### 2. Initialize & Bootstrap APIs + Artifact Registry

On a fresh project, create the APIs, Artifact Registry repository (and Secret Manager container if `use_vertex_ai = false`) first so there is a repository to push the Docker image into:

```bash
terraform init
terraform apply \
  -target=google_project_service.required \
  -target=google_artifact_registry_repository.app
```

*(If using `use_vertex_ai = false`, also target `-target=google_secret_manager_secret.gemini_api_key` and populate the secret version out-of-band:)*
```bash
printf '%s' "YOUR_GEMINI_API_KEY" | \
  gcloud secrets versions add flightplanner-gemini-api-key \
    --project="your-gcp-project-id" --data-file=-
```

### 3. Build & Push the Docker Image to Artifact Registry

From the repository root (using either Cloud Build or local Docker):

```bash
cd ..

# Option 1: Build remotely in GCP with Cloud Build (no local Docker daemon needed)
gcloud builds submit \
  --project="your-gcp-project-id" \
  --tag="us-central1-docker.pkg.dev/your-gcp-project-id/flightplanner/flightplanner-adk:latest" .

# Option 2: Build and push with local Docker CLI
gcloud auth configure-docker us-central1-docker.pkg.dev --quiet
docker build -t "us-central1-docker.pkg.dev/your-gcp-project-id/flightplanner/flightplanner-adk:latest" .
docker push "us-central1-docker.pkg.dev/your-gcp-project-id/flightplanner/flightplanner-adk:latest"
```

### 4. Provision the Full Stack with Terraform

```bash
cd terraform
terraform plan
terraform apply
```

### 5. Open the Secured ADK Web UI

Run the proxy command printed by `terraform output proxy_command`:

```bash
$(terraform output -raw proxy_command)
# Then open http://localhost:8080 in Chrome
```

## Remote State (Recommended for Teams & CI/CD)

1. Create a versioned GCS bucket for state (e.g., `your-gcp-project-id-terraform-state`).
2. Uncomment `backend "gcs" {}` in `versions.tf`.
3. Copy `backend.hcl.example` to `backend.hcl`, update the bucket name, and run:
   ```bash
   terraform init -backend-config=backend.hcl
   ```

## Teardown

```bash
cd terraform
terraform destroy
```
