"""Unit tests for db-replicator. Cloud SQL is replaced by an in-memory fake."""

from __future__ import annotations

import base64
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import httplib2
import pytest
from cloudevents.http import CloudEvent
from googleapiclient.errors import HttpError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # noqa: E402

ENV = {
    "EXPORT_PROJECT": "proj",
    "EXPORT_INSTANCE": "inst",
    "EXPORT_DATABASE": "production",
    "EXPORT_BUCKET": "bucket",
}


class FakeRequest:
    def __init__(self, result):
        self._result = result

    def execute(self):
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class FakeSqlAdmin:
    """The slice of the sqladmin v1 client that the function uses."""

    def __init__(self, start, polls=()):
        self.start = start
        self.polls = list(polls)
        self.export_calls = []
        self.get_calls = []

    def instances(self):
        return self

    def operations(self):
        return self

    def export(self, **kwargs):
        self.export_calls.append(kwargs)
        return FakeRequest(self.start)

    def get(self, **kwargs):
        self.get_calls.append(kwargs)
        return FakeRequest(self.polls.pop(0))


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def pubsub_event(event_id="1234567890", time="2026-12-06T11:00:02.455Z"):
    # The body names a different instance on purpose: the function must ignore it.
    body = json.dumps({"instance": "other-instance", "project": "other-project"}).encode()
    data = {
        "message": {"data": base64.b64encode(body).decode(), "messageId": event_id},
        "subscription": "projects/p/subscriptions/s",
    }
    attributes = {
        "id": event_id,
        "source": "//pubsub.googleapis.com/projects/p/topics/t",
        "type": "google.cloud.pubsub.topic.v1.messagePublished",
        "specversion": "1.0",
        "time": time,
    }
    return CloudEvent(attributes, data)


def log_lines(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def http_403():
    resp = httplib2.Response({"status": 403, "reason": "Forbidden"})
    content = b'{"error": {"code": 403, "message": "The client is not authorized to make this request."}}'
    return HttpError(resp, content)


@pytest.fixture
def env(monkeypatch):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(main, "POLL_INTERVAL_SECONDS", 0)


# --- the real Cloud SQL Admin client --------------------------------------------


def test_build_client_targets_the_sqladmin_v1_endpoints(monkeypatch):
    """Build the real client from the bundled discovery doc; construct requests, never send them."""
    import google.auth
    from google.auth.credentials import AnonymousCredentials

    monkeypatch.setattr(google.auth, "default", lambda *args, **kwargs: (AnonymousCredentials(), "p"))
    client = main.build_client()

    export = client.instances().export(project="p", instance="i", body={"exportContext": {}})
    poll = client.operations().get(project="p", operation="op")

    assert (export.method, export.uri.split("?")[0]) == (
        "POST",
        "https://sqladmin.googleapis.com/v1/projects/p/instances/i/export",
    )
    assert (poll.method, poll.uri.split("?")[0]) == (
        "GET",
        "https://sqladmin.googleapis.com/v1/projects/p/operations/op",
    )


# --- naming and parsing -------------------------------------------------------


def test_export_uri_uses_event_time_and_a_sanitized_event_id():
    when = datetime(2026, 12, 6, 11, 0, 2, tzinfo=UTC)
    assert (
        main.export_uri("bucket", "production", when, "12/34;x")
        == "gs://bucket/production/2026-12-06T110002Z-1234x.sql.gz"
    )


def test_export_uri_without_event_id_is_still_valid():
    when = datetime(2026, 12, 6, tzinfo=UTC)
    assert main.export_uri("b", "db", when, None) == "gs://b/db/2026-12-06T000000Z-no-event-id.sql.gz"


@pytest.mark.parametrize(
    "raw",
    ["2026-12-06T11:00:02.455Z", "2026-12-06T03:00:02.455-08:00", "2026-12-06T11:00:02.455+00:00"],
)
def test_event_time_normalizes_rfc3339_to_utc(raw):
    assert main.event_time(raw) == datetime(2026, 12, 6, 11, 0, 2, 455000, tzinfo=UTC)


@pytest.mark.parametrize("raw", [None, "", "not-a-time"])
def test_event_time_falls_back_to_now(raw):
    before = datetime.now(UTC)
    assert before <= main.event_time(raw) <= datetime.now(UTC)


def test_load_config_names_every_missing_setting():
    with pytest.raises(ValueError, match="EXPORT_DATABASE, EXPORT_BUCKET"):
        main.load_config({"EXPORT_PROJECT": "p", "EXPORT_INSTANCE": "i"})


def test_load_config_reads_poll_timeout_override():
    assert main.load_config({**ENV, "EXPORT_POLL_TIMEOUT_SECONDS": "30"})["poll_timeout"] == 30


# --- run_export ---------------------------------------------------------------


def test_run_export_sends_one_database_and_waits_until_done():
    client = FakeSqlAdmin(
        {"name": "op-1", "status": "PENDING"},
        polls=[{"name": "op-1", "status": "RUNNING"}, {"name": "op-1", "status": "DONE"}],
    )
    clock = FakeClock()
    config = main.load_config(ENV)

    op = main.run_export(client, config, "gs://bucket/x.sql.gz", sleep=clock.sleep, monotonic=clock.monotonic)

    assert op["status"] == "DONE"
    assert client.export_calls == [
        {
            "project": "proj",
            "instance": "inst",
            "body": {
                "exportContext": {
                    "fileType": "SQL",
                    "uri": "gs://bucket/x.sql.gz",
                    "databases": ["production"],
                }
            },
        }
    ]
    assert client.get_calls == [{"project": "proj", "operation": "op-1"}] * 2


def test_run_export_raises_when_the_operation_reports_an_error():
    client = FakeSqlAdmin(
        {"name": "op-1", "status": "PENDING"},
        polls=[{"name": "op-1", "status": "DONE", "error": {"errors": [{"code": "X", "message": "boom"}]}}],
    )
    clock = FakeClock()
    with pytest.raises(main.ExportError, match="X: boom"):
        main.run_export(
            client, main.load_config(ENV), "gs://b/x", sleep=clock.sleep, monotonic=clock.monotonic
        )


def test_run_export_stops_waiting_at_the_deadline():
    running = {"name": "op-1", "status": "RUNNING"}
    client = FakeSqlAdmin(running, polls=[running] * 10)
    clock = FakeClock()
    config = {**main.load_config(ENV), "poll_timeout": 25}

    op = main.run_export(client, config, "gs://b/x", sleep=clock.sleep, monotonic=clock.monotonic)

    assert op["status"] == "RUNNING"
    assert len(client.get_calls) == 3  # polls at t=10, 20, 30; then the deadline has passed


# --- main (the deployed entry point) -----------------------------------------


def test_main_exports_the_configured_database_and_ignores_the_message_body(env, monkeypatch, capsys):
    client = FakeSqlAdmin({"name": "op-1", "status": "DONE"})
    monkeypatch.setattr(main, "build_client", lambda: client)

    main.main(pubsub_event())

    call = client.export_calls[0]
    assert (call["project"], call["instance"]) == ("proj", "inst")
    assert call["body"]["exportContext"]["databases"] == ["production"]
    assert (
        call["body"]["exportContext"]["uri"] == "gs://bucket/production/2026-12-06T110002Z-1234567890.sql.gz"
    )
    lines = log_lines(capsys)
    assert [(entry["severity"], entry["message"]) for entry in lines] == [
        ("INFO", "EXPORT_STARTED"),
        ("INFO", "EXPORT_SUCCEEDED"),
    ]
    assert all(entry["component"] == "db-replicator" for entry in lines)


def test_main_maps_a_redelivered_message_to_the_same_object(env, monkeypatch):
    client = FakeSqlAdmin({"name": "op-1", "status": "DONE"})
    monkeypatch.setattr(main, "build_client", lambda: client)

    main.main(pubsub_event())
    main.main(pubsub_event())

    uris = {call["body"]["exportContext"]["uri"] for call in client.export_calls}
    assert len(uris) == 1


def test_main_logs_an_error_and_returns_when_the_api_refuses(env, monkeypatch, capsys):
    # The failure seen in production since September 2026.
    client = FakeSqlAdmin(http_403())
    monkeypatch.setattr(main, "build_client", lambda: client)

    main.main(pubsub_event())  # must not raise: raising makes Pub/Sub redeliver

    (entry,) = log_lines(capsys)
    assert entry["severity"] == "ERROR"
    assert entry["message"] == "EXPORT_FAILED"
    assert "HttpError" in entry["error"]
    assert "not authorized" in entry["error"]
    assert entry["event_id"] == "1234567890"


def test_main_logs_an_error_when_the_export_operation_fails(env, monkeypatch, capsys):
    client = FakeSqlAdmin(
        {"name": "op-1", "status": "PENDING"},
        polls=[{"name": "op-1", "status": "DONE", "error": {"errors": [{"code": "X", "message": "exists"}]}}],
    )
    monkeypatch.setattr(main, "build_client", lambda: client)

    main.main(pubsub_event())

    entries = log_lines(capsys)
    assert entries[-1]["severity"] == "ERROR"
    assert "ExportError: X: exists" in entries[-1]["error"]


def test_main_logs_an_error_when_configuration_is_missing(monkeypatch, capsys):
    for key in ENV:
        monkeypatch.delenv(key, raising=False)

    def fail():
        raise AssertionError("the client must not be built without configuration")

    monkeypatch.setattr(main, "build_client", fail)

    main.main(pubsub_event())

    (entry,) = log_lines(capsys)
    assert (entry["severity"], entry["message"]) == ("ERROR", "EXPORT_FAILED")
    assert "missing environment variables" in entry["error"]


def test_main_warns_when_the_export_is_still_running(env, monkeypatch, capsys):
    monkeypatch.setenv("EXPORT_POLL_TIMEOUT_SECONDS", "0")
    client = FakeSqlAdmin({"name": "op-1", "status": "RUNNING"})
    monkeypatch.setattr(main, "build_client", lambda: client)

    main.main(pubsub_event())

    entries = log_lines(capsys)
    assert (entries[-1]["severity"], entries[-1]["message"]) == ("WARNING", "EXPORT_STILL_RUNNING")
