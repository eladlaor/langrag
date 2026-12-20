#!/usr/bin/env bash
# Resume one paused MongoDB Atlas cluster and wait until it is serving again.
# Runs every morning as the Cloud Run Job `langrag-cluster-resume`, replacing the manual
# "Resume" click after the org's nightly pauser has paused the cluster.
#
# Fails fast: any error exits non-zero, so the Cloud Run Job execution is marked failed.
# Already-running clusters are a no-op (exit 0), so re-runs are safe.
#
# Required env: ATLAS_CLIENT_ID, ATLAS_CLIENT_SECRET (Atlas service account, from Secret Manager),
#               ATLAS_PROJECT_ID (Atlas project / group id), ATLAS_CLUSTER_NAME
# Optional env: RESUME_WAIT_SECONDS (default 1200), RESUME_POLL_SECONDS (default 30),
#               ATLAS_API_BASE (default https://cloud.mongodb.com; overridden only in tests)
set -euo pipefail

: "${ATLAS_CLIENT_ID:?ATLAS_CLIENT_ID is not set}"
: "${ATLAS_CLIENT_SECRET:?ATLAS_CLIENT_SECRET is not set}"
: "${ATLAS_PROJECT_ID:?ATLAS_PROJECT_ID is not set}"
: "${ATLAS_CLUSTER_NAME:?ATLAS_CLUSTER_NAME is not set}"

API_BASE="${ATLAS_API_BASE:-https://cloud.mongodb.com}"
WAIT_SECONDS="${RESUME_WAIT_SECONDS:-1200}"
POLL_SECONDS="${RESUME_POLL_SECONDS:-30}"
ATLAS_MEDIA_TYPE="application/vnd.atlas.2024-08-05+json"
CLUSTER_URL="${API_BASE}/api/atlas/v2/groups/${ATLAS_PROJECT_ID}/clusters/${ATLAS_CLUSTER_NAME}"
STATE_IDLE="IDLE"

log() {
  jq -cn --arg severity "$1" --arg message "$2" --arg cluster "${ATLAS_CLUSTER_NAME}" \
    '{severity: $severity, message: $message, cluster: $cluster}'
}
trap 'log ERROR "cluster resume failed at line ${LINENO}"' ERR

# Read one required top-level field. Not `jq -e`: it exits 1 on a legitimate `false` value.
field() {
  jq -r --arg key "$1" '.[$key] | if . == null then error("missing field \($key)") else . end'
}

access_token="$(curl -fsS -u "${ATLAS_CLIENT_ID}:${ATLAS_CLIENT_SECRET}" \
  -H "Accept: application/json" \
  -d "grant_type=client_credentials" \
  "${API_BASE}/api/oauth/token" | field access_token)"

get_cluster() {
  curl -fsS -H "Authorization: Bearer ${access_token}" -H "Accept: ${ATLAS_MEDIA_TYPE}" "${CLUSTER_URL}"
}

cluster="$(get_cluster)"
paused="$(field paused <<<"${cluster}")"
state="$(field stateName <<<"${cluster}")"
log INFO "cluster status paused=${paused} state=${state}"

if [ "${paused}" = "true" ]; then
  curl -fsS -o /dev/null -X PATCH \
    -H "Authorization: Bearer ${access_token}" \
    -H "Accept: ${ATLAS_MEDIA_TYPE}" -H "Content-Type: ${ATLAS_MEDIA_TYPE}" \
    -d '{"paused": false}' "${CLUSTER_URL}"
  log INFO "resume requested"
elif [ "${state}" = "${STATE_IDLE}" ]; then
  log INFO "cluster already running, nothing to do"
  exit 0
fi

deadline=$(( SECONDS + WAIT_SECONDS ))
while (( SECONDS < deadline )); do
  sleep "${POLL_SECONDS}"
  cluster="$(get_cluster)"
  paused="$(field paused <<<"${cluster}")"
  state="$(field stateName <<<"${cluster}")"
  if [ "${paused}" = "false" ] && [ "${state}" = "${STATE_IDLE}" ]; then
    log INFO "cluster resumed and idle"
    exit 0
  fi
  log INFO "waiting paused=${paused} state=${state}"
done

log ERROR "cluster not running after ${WAIT_SECONDS}s paused=${paused} state=${state}"
exit 1
