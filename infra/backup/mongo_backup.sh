#!/usr/bin/env bash
# Dump one MongoDB database to a gzipped archive and upload it to GCS.
# Fails fast: any error exits non-zero, so the Cloud Run Job execution is marked failed
# and the staleness alert ("langrag-mongo-backup stale") eventually fires.
#
# Required env: MONGODB_URI (from Secret Manager), BACKUP_DATABASE_NAME,
#               BACKUP_GCS_BUCKET, BACKUP_GCS_PREFIX (e.g. langrag/daily/)
set -euo pipefail

: "${MONGODB_URI:?MONGODB_URI is not set}"
: "${BACKUP_DATABASE_NAME:?BACKUP_DATABASE_NAME is not set}"
: "${BACKUP_GCS_BUCKET:?BACKUP_GCS_BUCKET is not set}"
: "${BACKUP_GCS_PREFIX:?BACKUP_GCS_PREFIX is not set}"

METADATA_TOKEN_URL="http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
GCS_UPLOAD_URL="https://storage.googleapis.com/upload/storage/v1/b/${BACKUP_GCS_BUCKET}/o"

log() { printf '{"severity":"%s","message":"%s"}\n' "$1" "$2"; }
trap 'log ERROR "backup failed at line ${LINENO}"' ERR

timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
object_name="${BACKUP_GCS_PREFIX}${BACKUP_DATABASE_NAME}-${timestamp}.archive.gz"
archive_path="$(mktemp /tmp/backup.XXXXXX)"

log INFO "mongodump start db=${BACKUP_DATABASE_NAME}"
mongodump --uri "${MONGODB_URI}" --db "${BACKUP_DATABASE_NAME}" --archive="${archive_path}" --gzip --quiet
archive_bytes="$(stat -c %s "${archive_path}")"
if [ "${archive_bytes}" -le 0 ]; then
  log ERROR "mongodump produced an empty archive"
  exit 1
fi
log INFO "mongodump done bytes=${archive_bytes}"

access_token="$(curl -fsS -H 'Metadata-Flavor: Google' "${METADATA_TOKEN_URL}" \
  | sed -E 's/.*"access_token":"([^"]+)".*/\1/')"

curl -fsS -o /dev/null -X POST \
  -H "Authorization: Bearer ${access_token}" \
  -H "Content-Type: application/gzip" \
  --data-binary "@${archive_path}" \
  "${GCS_UPLOAD_URL}?uploadType=media&ifGenerationMatch=0&name=${object_name//\//%2F}"

rm -f "${archive_path}"
log INFO "backup uploaded gs://${BACKUP_GCS_BUCKET}/${object_name} bytes=${archive_bytes}"
