#!/usr/bin/env bash
# Local end-to-end smoke test. Runs the real functions-framework + gunicorn server on
# the real main.py and sends it a Pub/Sub delivery shaped like Eventarc's (a binary-mode
# CloudEvent). Only the Cloud SQL client is faked (tests/smoke_entry.py), so nothing
# leaves this machine.
#
# Usage: tests/smoke_test.sh <venv-bin-dir>   (a venv with requirements.txt installed)
set -euo pipefail
cd "$(dirname "$0")/.."
BIN="${1:?usage: tests/smoke_test.sh <venv-bin-dir>}"
PORT="${PORT:-8099}"
export EXPORT_PROJECT=example-project EXPORT_INSTANCE=example-instance
export EXPORT_DATABASE=production EXPORT_BUCKET=example-bucket
# functions-framework runs gunicorn at log level "error"; raise it so the banner shows.
export GUNICORN_LOG_LEVEL=info

post_event() {
  local data
  # The message body names another instance; the function must ignore it.
  data=$(printf '{"instance":"other-instance","project":"other-project"}' | base64)
  curl -s -o /dev/null -w "%{http_code}" -X POST "http://127.0.0.1:${PORT}/" \
    -H "Content-Type: application/json" \
    -H "ce-specversion: 1.0" \
    -H "ce-id: 9876543210" \
    -H "ce-type: google.cloud.pubsub.topic.v1.messagePublished" \
    -H "ce-source: //pubsub.googleapis.com/projects/example-project/topics/example-topic" \
    -H "ce-time: 2026-12-06T11:00:02.455Z" \
    -d "{\"message\":{\"data\":\"${data}\",\"messageId\":\"9876543210\"},\"subscription\":\"projects/example-project/subscriptions/smoke\"}"
}

run_case() {
  local mode="$1" expected="$2" log pid code
  log=$(mktemp)
  FAKE_MODE="$mode" "$BIN/functions-framework" --source tests/smoke_entry.py --target main \
    --signature-type cloudevent --host 127.0.0.1 --port "$PORT" >"$log" 2>&1 &
  pid=$!
  for _ in $(seq 1 50); do
    curl -s -o /dev/null "http://127.0.0.1:${PORT}/" && break
    sleep 0.2
  done
  code=$(post_event)
  sleep 0.5
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true

  "$BIN/python" - "$log" "$code" "$expected" <<'EOF'
import json, sys
log_path, code, expected = sys.argv[1:4]
text = open(log_path).read()
entries = []
for line in text.splitlines():
    try:
        entries.append(json.loads(line))
    except ValueError:
        pass
problems = []
if code != "200":
    problems.append(f"HTTP {code}, expected 200")
if "Starting gunicorn 27.0.1" not in text:
    problems.append("server was not gunicorn 27.0.1")
messages = [e.get("message") for e in entries if e.get("component") == "db-replicator"]
if expected not in messages:
    problems.append(f"no {expected} log line; saw {messages}")
exports = [e["fake_sqladmin_export"] for e in entries if "fake_sqladmin_export" in e]
if len(exports) != 1:
    problems.append(f"expected 1 export call, saw {len(exports)}")
else:
    ctx = exports[0]["body"]["exportContext"]
    want = "gs://example-bucket/production/2026-12-06T110002Z-9876543210.sql.gz"
    if exports[0].get("server") != "gunicorn/27.0.1":
        problems.append(f"request was served by {exports[0].get('server')}, not gunicorn/27.0.1")
    if exports[0]["instance"] != "example-instance":
        problems.append(f"exported instance {exports[0]['instance']} (message body was not ignored)")
    if ctx["databases"] != ["production"] or ctx["uri"] != want:
        problems.append(f"unexpected export context {ctx}")
severities = {e.get("message"): e.get("severity") for e in entries if e.get("component") == "db-replicator"}
print(f"  {expected}: HTTP {code}, severity {severities.get(expected)}, log messages {messages}")
if problems:
    print("  FAIL: " + "; ".join(problems))
    print(text)
    sys.exit(1)
EOF
  rm -f "$log"
}

echo "smoke: success path"
run_case ok EXPORT_SUCCEEDED
echo "smoke: failed export operation"
run_case fail EXPORT_FAILED
echo "smoke: all cases passed"
