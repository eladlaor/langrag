#!/usr/bin/env bash
# Build and (re)deploy the weekly podcast sync: image, service account, IAM, Cloud Run Job,
# Cloud Scheduler and its three alert policies. Idempotent: safe to re-run after a code change.
#
# The image is built from the COMMITTED tree at HEAD (git archive), so the tag always names
# the code it contains. Commit before deploying.
#
# Required environment:
#   PODCAST_SYNC_PROJECT_ID            GCP project that hosts the job, scheduler, secrets and alerts
#   PODCAST_SYNC_NOTIFICATION_CHANNEL  Monitoring channel resource name the alerts notify
#                                      (projects/<project>/notificationChannels/<id>)
# Optional: PODCAST_SYNC_REGION (default europe-west1), PODCAST_SYNC_SHOW (default mongodb-podcast),
#   PODCAST_SYNC_SA (default langrag-podcast-sync@<project>.iam.gserviceaccount.com),
#   PODCAST_SYNC_MAX_COST_USD (default 2), PODCAST_SYNC_MONGODB_SECRET (default langrag-mongodb-uri),
#   PODCAST_SYNC_OPENAI_SECRET (default langrag-openai-key).
set -euo pipefail

PROJECT_ID="${PODCAST_SYNC_PROJECT_ID:?set PODCAST_SYNC_PROJECT_ID to the GCP project id}"
NOTIFICATION_CHANNEL="${PODCAST_SYNC_NOTIFICATION_CHANNEL:?set PODCAST_SYNC_NOTIFICATION_CHANNEL to the alert email channel resource name}"
REGION="${PODCAST_SYNC_REGION:-europe-west1}"
SHOW="${PODCAST_SYNC_SHOW:-mongodb-podcast}"
SA_NAME="langrag-podcast-sync"
SYNC_SA="${PODCAST_SYNC_SA:-${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com}"
MAX_COST_USD="${PODCAST_SYNC_MAX_COST_USD:-2}"
MONGODB_SECRET="${PODCAST_SYNC_MONGODB_SECRET:-langrag-mongodb-uri}"
OPENAI_SECRET="${PODCAST_SYNC_OPENAI_SECRET:-langrag-openai-key}"
JOB_NAME="langrag-podcast-sync"
SCHEDULER_JOB_NAME="langrag-podcast-sync-weekly"
SCHEDULE="0 8 * * 4"
SCHEDULE_TIME_ZONE="Asia/Jerusalem"
DATABASE_NAME="langrag"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(git -C "${SCRIPT_DIR}" rev-parse --show-toplevel)"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/langrag/${JOB_NAME}:$(git -C "${REPO_ROOT}" rev-parse --short HEAD)"

# --- Image: build context = the committed pyproject.toml, uv.lock and src/ only ---------------
CONTEXT_DIR="$(mktemp -d)"
trap 'rm -rf "${CONTEXT_DIR}"' EXIT
git -C "${REPO_ROOT}" archive HEAD pyproject.toml uv.lock src | tar -x -C "${CONTEXT_DIR}"
git -C "${REPO_ROOT}" show HEAD:infra/podcast_sync/Dockerfile > "${CONTEXT_DIR}/Dockerfile"
gcloud builds submit --project "${PROJECT_ID}" --region "${REGION}" --tag "${IMAGE}" "${CONTEXT_DIR}"

# --- Service account: reads two secrets, may run this one job, nothing else -------------------
if ! gcloud iam service-accounts describe "${SYNC_SA}" --project "${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${SA_NAME}" --project "${PROJECT_ID}" \
    --display-name "LangRAG weekly podcast sync (Cloud Run Job ${JOB_NAME})"
fi
for SECRET in "${MONGODB_SECRET}" "${OPENAI_SECRET}"; do
  gcloud secrets add-iam-policy-binding "${SECRET}" --project "${PROJECT_ID}" \
    --member "serviceAccount:${SYNC_SA}" --role roles/secretmanager.secretAccessor --condition=None >/dev/null
done

# --- Job --------------------------------------------------------------------------------------
gcloud run jobs deploy "${JOB_NAME}" --project "${PROJECT_ID}" --region "${REGION}" \
  --image "${IMAGE}" --service-account "${SYNC_SA}" \
  --args="--show,${SHOW}" \
  --set-secrets "MONGODB_URI=${MONGODB_SECRET}:latest,OPENAI_API_KEY=${OPENAI_SECRET}:latest" \
  --set-env-vars "MONGODB_DATABASE=${DATABASE_NAME},PODCAST_SYNC_MAX_COST_USD=${MAX_COST_USD}" \
  --cpu 1 --memory 1Gi --max-retries 1 --task-timeout 1800s

# The scheduler calls the Jobs API as the sync SA, so it may run this one job and nothing else.
gcloud run jobs add-iam-policy-binding "${JOB_NAME}" --project "${PROJECT_ID}" --region "${REGION}" \
  --member "serviceAccount:${SYNC_SA}" --role roles/run.invoker >/dev/null

# --- Schedule ---------------------------------------------------------------------------------
RUN_URI="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/${JOB_NAME}:run"
if gcloud scheduler jobs describe "${SCHEDULER_JOB_NAME}" --project "${PROJECT_ID}" --location "${REGION}" >/dev/null 2>&1; then
  VERB=update
else
  VERB=create
fi
gcloud scheduler jobs "${VERB}" http "${SCHEDULER_JOB_NAME}" --project "${PROJECT_ID}" --location "${REGION}" \
  --schedule "${SCHEDULE}" --time-zone "${SCHEDULE_TIME_ZONE}" \
  --uri "${RUN_URI}" --http-method POST \
  --oauth-service-account-email "${SYNC_SA}" \
  --oauth-token-scope "https://www.googleapis.com/auth/cloud-platform"

# --- Alerts: failed execution, no success in 8 days, new episode ingested ---------------------
python3 -I "${SCRIPT_DIR}/upsert_alert_policies.py" \
  --project "${PROJECT_ID}" --job "${JOB_NAME}" --region "${REGION}" \
  --notification-channel "${NOTIFICATION_CHANNEL}"
