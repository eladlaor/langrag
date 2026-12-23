"""Create or update the three Cloud Monitoring alert policies of the podcast sync job.

Policies are matched by display name, so re-running updates them in place.
Stdlib only: it runs from the deploy script on the operator's machine and
authenticates with `gcloud auth print-access-token`.

    python3 -I upsert_alert_policies.py --project P --job J --region R --notification-channel C
"""

import argparse
import json
import subprocess
import sys
import urllib.error
import urllib.request

MONITORING_API = "https://monitoring.googleapis.com/v3"
# Must match constants.PODCAST_SYNC_SUMMARY_EVENT (this script runs outside the app's venv).
SUMMARY_EVENT = "podcast_sync_summary"
STALE_AFTER = "8d"
FAILED_WINDOW = "1h"
AUTO_CLOSE_SECONDS = "604800s"
LOG_ALERT_AUTO_CLOSE_SECONDS = "1800s"
LOG_ALERT_RATE_LIMIT_SECONDS = "300s"


def _execution_count(job: str, result: str, window: str) -> str:
    return f'sum(sum_over_time(run_googleapis_com:job_completed_execution_count{{monitored_resource="cloud_run_job",job_name="{job}",result="{result}"}}[{window}]))'


def build_policies(project: str, job: str, region: str, channel: str) -> list[dict]:
    logs_hint = f"Logs: Cloud Logging, resource.type=cloud_run_job, resource.labels.job_name={job} (project {project}, {region})."
    common = {"combiner": "OR", "enabled": True, "notificationChannels": [channel]}
    return [
        {
            **common,
            "displayName": f"{job} failed",
            "severity": "ERROR",
            "documentation": {
                "mimeType": "text/markdown",
                "content": f"An execution of Cloud Run Job {job} failed (after its retry). The weekly podcast sync did not finish; new episodes may be missing from the corpus. {logs_hint} Look for event=podcast_sync_failed. Re-run: gcloud run jobs execute {job} --region {region} --wait.",
            },
            "conditions": [
                {
                    "displayName": f"failed execution in the last {FAILED_WINDOW}",
                    "conditionPrometheusQueryLanguage": {"query": f"{_execution_count(job, 'failed', FAILED_WINDOW)} > 0", "duration": "0s", "evaluationInterval": "300s"},
                }
            ],
            "alertStrategy": {"notificationPrompts": ["OPENED"], "autoClose": AUTO_CLOSE_SECONDS},
        },
        {
            **common,
            "displayName": f"{job} stale",
            "severity": "WARNING",
            "documentation": {
                "mimeType": "text/markdown",
                "content": f"No successful execution of Cloud Run Job {job} in {STALE_AFTER}. It runs weekly (Thursdays 08:00 Asia/Jerusalem, scheduler {job}-weekly). Check the scheduler and the job's executions. {logs_hint}",
            },
            "conditions": [
                {
                    "displayName": f"no succeeded execution in {STALE_AFTER}",
                    "conditionPrometheusQueryLanguage": {"query": f"({_execution_count(job, 'succeeded', STALE_AFTER)} or vector(0)) < 1", "duration": "0s", "evaluationInterval": "3600s"},
                }
            ],
            "alertStrategy": {"notificationPrompts": ["OPENED", "CLOSED"], "autoClose": AUTO_CLOSE_SECONDS},
        },
        {
            **common,
            "displayName": "new podcast episode ingested",
            "severity": "WARNING",
            "documentation": {
                "mimeType": "text/markdown",
                "content": f"The weekly podcast sync ({job}) added ${{log.extracted_label.episodes_added}} new episode(s) of ${{log.extracted_label.show}} to the LangRAG corpus. Informational: nothing to do. {logs_hint}",
            },
            "conditions": [
                {
                    "displayName": "sync summary reports episodes_added > 0",
                    "conditionMatchedLog": {
                        "filter": f'resource.type="cloud_run_job" AND resource.labels.job_name="{job}" AND jsonPayload.event="{SUMMARY_EVENT}" AND jsonPayload.episodes_added>0',
                        "labelExtractors": {"show": "EXTRACT(jsonPayload.show)", "episodes_added": "EXTRACT(jsonPayload.episodes_added)"},
                    },
                }
            ],
            "alertStrategy": {"notificationRateLimit": {"period": LOG_ALERT_RATE_LIMIT_SECONDS}, "autoClose": LOG_ALERT_AUTO_CLOSE_SECONDS},
        },
    ]


def _access_token() -> str:
    return subprocess.run(["gcloud", "auth", "print-access-token"], check=True, capture_output=True, text=True).stdout.strip()


def _call(method: str, url: str, token: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {url} failed: HTTP {e.code}: {e.read().decode(errors='replace')}") from e


def upsert(project: str, policies: list[dict]) -> None:
    token = _access_token()
    base = f"{MONITORING_API}/projects/{project}/alertPolicies"
    existing: dict[str, str] = {}
    page_token = ""
    while True:
        page = _call("GET", f"{base}?pageToken={page_token}", token)
        existing.update({p["displayName"]: p["name"] for p in page.get("alertPolicies", [])})
        page_token = page.get("nextPageToken", "")
        if not page_token:
            break
    for policy in policies:
        name = existing.get(policy["displayName"])
        if name:
            mask = ",".join(["displayName", "documentation", "conditions", "combiner", "enabled", "notificationChannels", "alertStrategy", "severity"])
            _call("PATCH", f"{MONITORING_API}/{name}?updateMask={mask}", token, policy)
            print(f"updated alert policy: {policy['displayName']}")
        else:
            created = _call("POST", base, token, policy)
            print(f"created alert policy: {policy['displayName']} ({created['name']})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--notification-channel", required=True)
    args = parser.parse_args()
    upsert(args.project, build_policies(args.project, args.job, args.region, args.notification_channel))
    return 0


if __name__ == "__main__":
    sys.exit(main())
