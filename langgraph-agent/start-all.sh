#!/usr/bin/env bash
# One Render service: local WireUp backend (MCP + tools) and the hosted agent.
set -euo pipefail

mkdir -p /app/data /workspace
umask 077

secret_value() {
  local name="$1"
  local file_name="$2"
  local min_length="${3:-1}"
  local current="${!name:-}"
  if (( ${#current} >= min_length )); then
    printf '%s' "$current"
    return
  fi
  local path="/app/data/${file_name}"
  if [[ -s "$path" ]]; then
    current="$(cat "$path")"
    if (( ${#current} >= min_length )); then
      printf '%s' "$current"
      return
    fi
  fi
  local value
  value="$(/opt/agent-venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(48))')"
  printf '%s' "$value" > "$path"
  printf '%s' "$value"
}

# A single shared secret is enough for backend ingress and agent-to-MCP calls.
if [[ -z "${WIREUP_ACCESS_TOKEN:-}" && -n "${WIREUP_SHARED_SECRET:-}" ]]; then
  export WIREUP_ACCESS_TOKEN="$WIREUP_SHARED_SECRET"
fi
export WIREUP_ACCESS_TOKEN="$(secret_value WIREUP_ACCESS_TOKEN wireup-access-token.txt)"
export WIREUP_MCP_TOKEN="${WIREUP_MCP_TOKEN:-$WIREUP_ACCESS_TOKEN}"
export JWT_SECRET_KEY="$(secret_value JWT_SECRET_KEY jwt-secret.txt 32)"
export AGENT_ADMIN_SECRET="$(secret_value AGENT_ADMIN_SECRET agent-admin-secret.txt)"

# Everything else defaults to the in-container backend, so no second service,
# tunnel, or public backend URL is needed.
export WIREUP_DEPLOYMENT="${WIREUP_DEPLOYMENT:-production}"
export WIREUP_PUBLIC_HEALTH="${WIREUP_PUBLIC_HEALTH:-true}"
export WIREUP_ALLOWED_ORIGINS="${WIREUP_ALLOWED_ORIGINS:-https://wireup-agent.onrender.com}"
export WIREUP_COOKIE_SAMESITE="${WIREUP_COOKIE_SAMESITE:-none}"
export WIREUP_COOKIE_SECURE="${WIREUP_COOKIE_SECURE:-true}"
export DATABASE_URL="${DATABASE_URL:-sqlite+aiosqlite:////app/data/wireup.db}"
export WIREUP_DATA_DIR="${WIREUP_DATA_DIR:-/app/data}"
export WIREUP_PROJECTS_DIR="${WIREUP_PROJECTS_DIR:-/app/data/wireup-projects}"

export WIREUP_MCP_URL="${WIREUP_MCP_URL:-http://127.0.0.1:8000/api/mcp/http}"
export AGENT_ACCOUNTS_FILE="${AGENT_ACCOUNTS_FILE:-/app/data/accounts.json}"
export AGENT_ALLOWED_ORIGINS="${AGENT_ALLOWED_ORIGINS:-https://wireup-agent.onrender.com}"
export AGENT_COOKIE_SAMESITE="${AGENT_COOKIE_SAMESITE:-none}"
export AGENT_COOKIE_SECURE="${AGENT_COOKIE_SECURE:-true}"
export WORKSPACE="${WORKSPACE:-/workspace}"
export ARDUINO_CLI_PATH="${ARDUINO_CLI_PATH:-/usr/local/bin/arduino-cli}"
export HOST="${HOST:-0.0.0.0}"

echo "[wireup] starting in-container backend on 127.0.0.1:8000"
/opt/backend-venv/bin/python -m uvicorn backend.app:app \
  --host 127.0.0.1 --port 8000 --workers 1 --no-access-log &
BACKEND_PID=$!

for _ in $(seq 1 60); do
  if /opt/backend-venv/bin/python - <<'PY' >/dev/null 2>&1
import urllib.request
urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=1).read()
PY
  then
    break
  fi
  if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
    echo "[wireup] backend exited during startup" >&2
    exit 1
  fi
  sleep 1
done

echo "[wireup] starting agent on ${PORT:-4097}"
/opt/agent-venv/bin/python -m lgraph_agent &
AGENT_PID=$!

cleanup() {
  kill "$BACKEND_PID" "$AGENT_PID" 2>/dev/null || true
}
trap cleanup INT TERM

set +e
wait -n "$BACKEND_PID" "$AGENT_PID"
status=$?
set -e
cleanup
wait "$BACKEND_PID" 2>/dev/null || true
wait "$AGENT_PID" 2>/dev/null || true
exit "$status"
