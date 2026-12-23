#!/usr/bin/env bash
# Build and (re)deploy the morning Atlas cluster resume: image, IAM, Cloud Run Job, Cloud Scheduler.
# Idempotent: safe to re-run after editing the Dockerfile or resume_cluster.sh.
# Setup steps (Atlas service account, secrets) live in docs/setup/SETUP_CLUSTER_RESUME.md.
#
# Required environment:
#   RESUME_PROJECT_ID  GCP project that hosts the job, scheduler and secrets
#   ATLAS_PROJECT_ID   Atlas project (group) id that owns the cluster
# Optional: RESUME_REGION (default europe-west1), ATLAS_CLUSTER_NAME (default podcast-mcp),
#   RESUME_SCHEDULE (default "0 7 * * *", Asia/Jerusalem), RESUME_SA (default
#   langrag-cluster-resume@<project>.iam.gserviceaccount.com).
set -euo pipefail

PROJECT_ID="${RESUME_PROJECT_ID:?set RESUME_PROJECT_ID to the GCP project id}"
ATLAS_PROJECT_ID="${ATLAS_PROJECT_ID:?set ATLAS_PROJECT_ID to the Atlas project id}"
REGION="${RESUME_REGION:-europe-west1}"
CLUSTER_NAME="${ATLAS_CLUSTER_NAME:-podcast-mcp}"
JOB_NAME="langrag-cluster-resume"
SCHEDULER_JOB_NAME="langrag-cluster-resume-morning"
SCHEDULE="${RESUME_SCHEDULE:-0 7 * * *}"
SCHEDULE_TIME_ZONE="Asia/Jerusalem"
SA_NAME="langrag-cluster-resume"
RESUME_SA="${RESUME_SA:-${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com}"
# All egress goes through Cloud NAT `langrag-nat` (static IP `langrag-egress-ip`), because the
# Atlas org requires an IP access list for the Admin API and Cloud Run's own egress IPs change.
VPC_NETWORK="default"
VPC_SUBNET="default"
SECRET_CLIENT_ID="langrag-atlas-resume-client-id"
SECRET_CLIENT_SECRET="langrag-atlas-resume-client-secret"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/langrag/${JOB_NAME}:$(git -C "$(dirname "$0")" rev-parse --short HEAD)"

cd "$(dirname "$0")"

if ! gcloud iam service-accounts describe "${RESUME_SA}" --project "${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${SA_NAME}" --project "${PROJECT_ID}" \
    --display-name "langrag Atlas cluster morning resume"
fi

for secret in "${SECRET_CLIENT_ID}" "${SECRET_CLIENT_SECRET}"; do
  gcloud secrets describe "${secret}" --project "${PROJECT_ID}" >/dev/null \
    || { echo "missing secret ${secret}; see docs/setup/SETUP_CLUSTER_RESUME.md" >&2; exit 1; }
  gcloud secrets add-iam-policy-binding "${secret}" --project "${PROJECT_ID}" \
    --member "serviceAccount:${RESUME_SA}" --role roles/secretmanager.secretAccessor --condition=None
done

gcloud builds submit --project "${PROJECT_ID}" --region "${REGION}" --tag "${IMAGE}" .

gcloud run jobs deploy "${JOB_NAME}" --project "${PROJECT_ID}" --region "${REGION}" \
  --image "${IMAGE}" --service-account "${RESUME_SA}" \
  --set-secrets "ATLAS_CLIENT_ID=${SECRET_CLIENT_ID}:latest,ATLAS_CLIENT_SECRET=${SECRET_CLIENT_SECRET}:latest" \
  --set-env-vars "ATLAS_PROJECT_ID=${ATLAS_PROJECT_ID},ATLAS_CLUSTER_NAME=${CLUSTER_NAME}" \
  --network "${VPC_NETWORK}" --subnet "${VPC_SUBNET}" --vpc-egress all-traffic \
  --cpu 1 --memory 256Mi --max-retries 1 --task-timeout 1500s

# The scheduler calls the Jobs API as the resume SA, so it may run this one job and nothing else.
gcloud run jobs add-iam-policy-binding "${JOB_NAME}" --project "${PROJECT_ID}" --region "${REGION}" \
  --member "serviceAccount:${RESUME_SA}" --role roles/run.invoker

RUN_URI="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/${JOB_NAME}:run"
if gcloud scheduler jobs describe "${SCHEDULER_JOB_NAME}" --project "${PROJECT_ID}" --location "${REGION}" >/dev/null 2>&1; then
  VERB=update
else
  VERB=create
fi
gcloud scheduler jobs "${VERB}" http "${SCHEDULER_JOB_NAME}" --project "${PROJECT_ID}" --location "${REGION}" \
  --schedule "${SCHEDULE}" --time-zone "${SCHEDULE_TIME_ZONE}" \
  --uri "${RUN_URI}" --http-method POST \
  --oauth-service-account-email "${RESUME_SA}" \
  --oauth-token-scope "https://www.googleapis.com/auth/cloud-platform"
