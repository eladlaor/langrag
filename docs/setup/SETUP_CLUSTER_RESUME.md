# Atlas Cluster Morning Resume

- [Summary](#summary)
- [How it works](#how-it-works)
- [One-time setup](#one-time-setup)
- [Deploy](#deploy)
- [Verify](#verify)
- [Known interactions](#known-interactions)

## Summary

The `podcast-mcp` Atlas cluster that backs `mcp.langrag.ai` is paused every night by the
org's cost-saving pauser. The Cloud Run Job `langrag-cluster-resume` resumes it every morning
at 07:00 Asia/Jerusalem, replacing the manual "Resume" click. To set it up: create an Atlas
service account, store its credentials in Secret Manager, run `deploy_resume_job.sh`.

## How it works

Cloud Scheduler (`langrag-cluster-resume-morning`) runs the job, which:

1. Gets an OAuth token for an Atlas service account.
2. Reads the cluster. If it is already running, it exits successfully and changes nothing.
3. If it is paused, it sends `PATCH {"paused": false}` to the Atlas Admin API.
4. Polls until the cluster is unpaused and `IDLE`, up to 20 minutes, else the run fails.

Source: `infra/cluster_resume/` (`resume_cluster.sh`, `Dockerfile`, `deploy_resume_job.sh`).

## One-time setup

1. **Atlas service account.** In the Atlas project that owns `podcast-mcp`:
   Project → Access Manager → Applications → Service Accounts → Create.
   Role: **Project Cluster Manager** (the least role that can pause and resume).
2. **API access list.** If the org requires an IP access list for API access, the job's
   Cloud Run egress IPs are dynamic and calls will fail with `IP_ADDRESS_NOT_ON_ACCESS_LIST`.
   Either leave the service account's access list empty (when the org allows it) or route
   the job through a static egress IP (Cloud NAT).
3. **Secrets.** Store the credentials in the GCP project, reading them from stdin so they
   never reach shell history:

   ```bash
   gcloud secrets create langrag-atlas-resume-client-id --project "$RESUME_PROJECT_ID" --data-file=-
   gcloud secrets create langrag-atlas-resume-client-secret --project "$RESUME_PROJECT_ID" --data-file=-
   ```

## Deploy

```bash
RESUME_PROJECT_ID=<gcp-project> ATLAS_PROJECT_ID=<atlas-project-id> \
  infra/cluster_resume/deploy_resume_job.sh
```

Optional overrides: `RESUME_SCHEDULE` (cron, default `0 7 * * *`), `ATLAS_CLUSTER_NAME`
(default `podcast-mcp`), `RESUME_REGION` (default `europe-west1`). Re-running is safe.

## Verify

```bash
gcloud run jobs execute langrag-cluster-resume --project "$RESUME_PROJECT_ID" \
  --region europe-west1 --wait
```

The last log line is `cluster resumed and idle` or `cluster already running, nothing to do`.

## Known interactions

- **Nightly backup.** `langrag-mongo-backup` runs at 03:30 Asia/Jerusalem. If the cluster
  is paused at that hour, the backup fails. Move the backup to after 07:00 if that happens.
- **Nights stay down.** Between the nightly pause and 07:00 the MCP has no database, so
  search calls fail.
