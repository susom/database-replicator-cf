"""Entry point for the local server smoke test: the real ``main``, with Cloud SQL faked.

functions-framework loads this file instead of main.py. Everything else is the
production path: gunicorn, CloudEvent decoding of a Pub/Sub delivery, and logging.
Set FAKE_MODE=fail to make the fake export operation fail.
"""

import json
import os
import sys
from pathlib import Path

import flask

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main as function  # noqa: E402

function.POLL_INTERVAL_SECONDS = 0


class _Call:
    def __init__(self, result):
        self._result = result

    def execute(self):
        return self._result


class _FakeSqlAdmin:
    def instances(self):
        return self

    def operations(self):
        return self

    def export(self, project, instance, body):
        # SERVER_SOFTWARE is set by the WSGI server that is handling this request.
        server = flask.request.environ.get("SERVER_SOFTWARE") if flask.has_request_context() else None
        record = {"project": project, "instance": instance, "body": body, "server": server}
        print(json.dumps({"fake_sqladmin_export": record}), flush=True)
        return _Call({"name": "op-smoke", "status": "PENDING"})

    def get(self, project, operation):
        if os.environ.get("FAKE_MODE") == "fail":
            error = {"errors": [{"code": "ERROR_OTHER", "message": "simulated export failure"}]}
            return _Call({"name": operation, "status": "DONE", "error": error})
        return _Call({"name": operation, "status": "DONE"})


function.build_client = _FakeSqlAdmin
main = function.main
