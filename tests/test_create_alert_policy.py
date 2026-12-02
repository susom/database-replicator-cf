"""Tests for ops/create_alert_policy.py. No network calls are made."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import create_alert_policy as cap  # noqa: E402

import main  # noqa: E402

ARGS = [
    "--project",
    "p",
    "--service",
    "svc",
    "--scheduler-job",
    "job",
    "--email",
    "a@x.org",
    "--email",
    "b@y.org",
]


def test_filter_covers_function_warnings_rejected_pushes_and_scheduler_failures():
    f = cap.alert_filter("svc", "job")
    assert f.count(") OR (") == 2
    assert 'resource.labels.service_name="svc"' in f
    assert 'jsonPayload.component="db-replicator" AND severity>=WARNING' in f
    assert 'httpRequest.status>=400 AND httpRequest.userAgent:"APIs-Google"' in f
    assert 'resource.labels.job_id="job" AND severity>=ERROR' in f


def test_filter_component_matches_what_the_function_logs():
    assert cap.COMPONENT == main.COMPONENT


def test_policy_body_has_one_log_condition_rate_limit_and_all_channels():
    body = cap.policy_body("svc", "job", ["c1", "c2", "c3"])
    assert len(body["conditions"]) == 1  # log-match policies allow exactly one condition
    assert "conditionMatchedLog" in body["conditions"][0]
    assert body["alertStrategy"]["notificationRateLimit"]["period"] == "3600s"
    assert body["notificationChannels"] == ["c1", "c2", "c3"]


def test_dry_run_prints_payloads_and_touches_nothing(monkeypatch, capsys):
    def boom(*args, **kwargs):
        raise AssertionError("dry run must not call gcloud or the API")

    monkeypatch.setattr(cap, "access_token", boom)
    monkeypatch.setattr(cap, "call", boom)

    assert cap.main([*ARGS, "--dry-run"]) == 0

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["body"]["labels"]["email_address"] for line in lines[:2]] == ["a@x.org", "b@y.org"]
    assert lines[2]["POST"].endswith("/projects/p/alertPolicies")
    assert len(lines[2]["body"]["notificationChannels"]) == 2


class FakeApi:
    def __init__(self, channels=(), policies=()):
        self.channels = list(channels)
        self.policies = list(policies)
        self.posts = []

    def list_all(self, url, token, key):
        return self.channels if key == "notificationChannels" else self.policies

    def call(self, method, url, token, body=None):
        assert method == "POST"
        self.posts.append((url.rsplit("/", 1)[-1], body))
        return {"name": f"projects/p/{url.rsplit('/', 1)[-1]}/{len(self.posts)}"}


@pytest.fixture
def api(monkeypatch):
    def install(**state):
        fake = FakeApi(**state)
        monkeypatch.setattr(cap, "access_token", lambda: "token")
        monkeypatch.setattr(cap, "list_all", fake.list_all)
        monkeypatch.setattr(cap, "call", fake.call)
        return fake

    return install


def test_creates_missing_channels_and_the_policy(api):
    fake = api(channels=[{"type": "email", "labels": {"email_address": "a@x.org"}, "name": "existing-a"}])

    assert cap.main(ARGS) == 0

    kinds = [kind for kind, _ in fake.posts]
    assert kinds == ["notificationChannels", "alertPolicies"]  # a@x.org reused, b@y.org created
    policy = fake.posts[-1][1]
    assert policy["notificationChannels"][0] == "existing-a"
    assert len(policy["notificationChannels"]) == 2


def test_rerun_leaves_an_existing_policy_unchanged(api, capsys):
    fake = api(
        channels=[
            {"type": "email", "labels": {"email_address": "a@x.org"}, "name": "ca"},
            {"type": "email", "labels": {"email_address": "b@y.org"}, "name": "cb"},
        ],
        policies=[{"displayName": cap.POLICY_NAME}],
    )

    assert cap.main(ARGS) == 0

    assert fake.posts == []
    assert "left unchanged" in capsys.readouterr().out
