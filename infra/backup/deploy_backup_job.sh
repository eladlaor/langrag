#!/usr/bin/env bash
# Build and (re)deploy the nightly MongoDB backup: image, IAM, Cloud Run Job, Cloud Scheduler.
# Idempotent: safe to re-run after editing the Dockerfile or mongo_backup.sh.
# Alerting (uptime "langrag-mcp down", staleness "langrag-mongo-backup stale") is created
# once via the Monitoring API and is not managed here.
#
# Required environment:
#   BACKUP_PROJECT_ID  GCP project that hosts the job, scheduler, secret and bucket
#   BACKUP_BUCKET      GCS bucket the archives are written to
# Optional: BACKUP_REGION (default europe-west1), BACKUP_SA (default
#   langrag-backup@<project>.iam.gserviceaccount.com), BACKUP_SECRET_NAME (default langrag-mongodb-uri).
set -euo pipefail

PROJECT_ID="${BACKUP_PROJECT_ID:?set BACKUP_PROJECT_ID to the GCP project id}"
REGION="${BACKUP_REGION:-europe-west1}"
JOB_NAME="langrag-mongo-backup"
SCHEDULER_JOB_NAME="langrag-mongo-backup-nightly"
SCHEDULE="30 3 * * *"
SCHEDULE_TIME_ZONE="Asia/Jerusalem"
BACKUP_SA="${BACKUP_SA:-langrag-backup@${PROJECT_ID}.iam.gserviceaccount.com}"
SECRET_NAME="${BACKUP_SECRET_NAME:-langrag-mongodb-uri}"
BUCKET="${BACKUP_BUCKET:?set BACKUP_BUCKET to the GCS bucket for backup archives}"
GCS_PREFIX="langrag/daily/"
DATABASE_NAME="langrag"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/langrag/${JOB_NAME}:$(git -C "$(dirname "$0")" rev-parse --short HEAD)"

cd "$(dirname "$0")"

gcloud builds submit --project "${PROJECT_ID}" --region "${REGION}" --tag "${IMAGE}" .

gcloud secrets add-iam-policy-binding "${SECRET_NAME}" --project "${PROJECT_ID}" \
  --member "serviceAccount:${BACKUP_SA}" --role roles/secretmanager.secretAccessor --condition=None
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" \
  --member "serviceAccount:${BACKUP_SA}" --role roles/storage.objectCreator

gcloud run jobs deploy "${JOB_NAME}" --project "${PROJECT_ID}" --region "${REGION}" \
  --image "${IMAGE}" --service-account "${BACKUP_SA}" \
  --set-secrets "MONGODB_URI=${SECRET_NAME}:latest" \
  --set-env-vars "BACKUP_DATABASE_NAME=${DATABASE_NAME},BACKUP_GCS_BUCKET=${BUCKET},BACKUP_GCS_PREFIX=${GCS_PREFIX}" \
  --cpu 1 --memory 512Mi --max-retries 1 --task-timeout 900s

# The scheduler calls the Jobs API as the backup SA, so it may run this one job and nothing else.
gcloud run jobs add-iam-policy-binding "${JOB_NAME}" --project "${PROJECT_ID}" --region "${REGION}" \
  --member "serviceAccount:${BACKUP_SA}" --role roles/run.invoker

RUN_URI="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/${JOB_NAME}:run"
if gcloud scheduler jobs describe "${SCHEDULER_JOB_NAME}" --project "${PROJECT_ID}" --location "${REGION}" >/dev/null 2>&1; then
  VERB=update
else
  VERB=create
fi
gcloud scheduler jobs "${VERB}" http "${SCHEDULER_JOB_NAME}" --project "${PROJECT_ID}" --location "${REGION}" \
  --schedule "${SCHEDULE}" --time-zone "${SCHEDULE_TIME_ZONE}" \
  --uri "${RUN_URI}" --http-method POST \
  --oauth-service-account-email "${BACKUP_SA}" \
  --oauth-token-scope "https://www.googleapis.com/auth/cloud-platform"
