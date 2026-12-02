#!/usr/bin/env python3
"""Create the db-replicator alert policy and its email channels. Safe to re-run.

One log-match alert policy fires when any of these shows up in Cloud Logging:

* a WARNING-or-worse line from the function (``EXPORT_FAILED`` or ``EXPORT_STILL_RUNNING``);
* a Pub/Sub push that the service rejected before the code ran (HTTP >= 400 from the
  ``APIs-Google`` user agent), for example after a lost ``run.invoker`` binding;
* a failed attempt of the Cloud Scheduler job.

It uses only the standard library and the caller's gcloud credentials:

    python3 ops/create_alert_policy.py --project PROJECT_ID --service SERVICE \
        --scheduler-job JOB --email a@example.org --email b@example.org [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.parse
import urllib.request
from collections.abc import Iterable, Sequence
from typing import Any

MONITORING = "https://monitoring.googleapis.com/v3"
POLICY_NAME = "db-replicator: export failed or unconfirmed"
COMPONENT = "db-replicator"  # matches main.COMPONENT


def alert_filter(service: str, scheduler_job: str) -> str:
    run = f'resource.type="cloud_run_revision" AND resource.labels.service_name="{service}"'
    return (
        f'({run} AND jsonPayload.component="{COMPONENT}" AND severity>=WARNING)'
        f' OR ({run} AND httpRequest.status>=400 AND httpRequest.userAgent:"APIs-Google")'
        f' OR (resource.type="cloud_scheduler_job" AND resource.labels.job_id="{scheduler_job}"'
        " AND severity>=ERROR)"
    )


def channel_body(email: str) -> dict[str, Any]:
    return {
        "type": "email",
        "displayName": f"db-replicator alerts: {email}",
        "labels": {"email_address": email},
    }


def policy_body(service: str, scheduler_job: str, channels: Iterable[str]) -> dict[str, Any]:
    return {
        "displayName": POLICY_NAME,
        "combiner": "OR",
        "conditions": [
            {
                "displayName": "db-replicator WARNING/ERROR, rejected push, or scheduler failure",
                "conditionMatchedLog": {"filter": alert_filter(service, scheduler_job)},
            }
        ],
        "alertStrategy": {"notificationRateLimit": {"period": "3600s"}, "autoClose": "86400s"},
        "notificationChannels": list(channels),
        "documentation": {
            "mimeType": "text/markdown",
            "content": "The scheduled database export failed or was not confirmed. "
            "See the database-replicator-cf README, section Operate.",
        },
    }


def access_token() -> str:
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["gcloud", "auth", "print-access-token"],  # noqa: S607 - gcloud from PATH
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def call(method: str, url: str, token: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(  # noqa: S310 - fixed https endpoint
        url,
        data=data,
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return json.load(response)


def list_all(url: str, token: str, key: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = None
    while True:
        page_url = f"{url}?pageToken={urllib.parse.quote(page)}" if page else url
        response = call("GET", page_url, token)
        items.extend(response.get(key, []))
        page = response.get("nextPageToken")
        if not page:
            return items


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--project", required=True)
    parser.add_argument("--service", required=True, help="Cloud Run service name of the function")
    parser.add_argument("--scheduler-job", required=True, help="Cloud Scheduler job id")
    parser.add_argument("--email", action="append", required=True, help="repeat for each recipient")
    parser.add_argument("--dry-run", action="store_true", help="print the API payloads; call nothing")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    base = f"{MONITORING}/projects/{args.project}"

    if args.dry_run:
        for email in args.email:
            print(json.dumps({"POST": f"{base}/notificationChannels", "body": channel_body(email)}))
        placeholders = [f"<channel for {email}>" for email in args.email]
        policy = policy_body(args.service, args.scheduler_job, placeholders)
        print(json.dumps({"POST": f"{base}/alertPolicies", "body": policy}))
        return 0

    token = access_token()
    existing = {
        channel.get("labels", {}).get("email_address"): channel["name"]
        for channel in list_all(f"{base}/notificationChannels", token, "notificationChannels")
        if channel.get("type") == "email"
    }
    channels = []
    for email in args.email:
        name = existing.get(email)
        if name:
            print(f"channel exists   {email}: {name}")
        else:
            name = call("POST", f"{base}/notificationChannels", token, channel_body(email))["name"]
            print(f"channel created  {email}: {name}")
        channels.append(name)

    policies = list_all(f"{base}/alertPolicies", token, "alertPolicies")
    if any(policy.get("displayName") == POLICY_NAME for policy in policies):
        print(f"policy exists    {POLICY_NAME!r} (left unchanged)")
        return 0
    created = call(
        "POST", f"{base}/alertPolicies", token, policy_body(args.service, args.scheduler_job, channels)
    )
    print(f"policy created   {created['name']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
