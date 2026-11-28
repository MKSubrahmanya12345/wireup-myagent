#!/usr/bin/env bash
# Run the agent box: the free-model relay on $PORT, OpenCode behind it.
#
#   https://<service>/v1/*            relay  (OpenCode's "model")
#   https://<service>/state           relay  (which free model is serving)
#   https://<service>/api/info        OpenCode 2.x server info
#   https://<service>/api/session/...  OpenCode 2.x sessions
#   https://<service>/event           OpenCode, streamed
#
# Required:
#   OPENCODE_API_KEY          key from https://opencode.ai/zen (free models only)
#   OPENCODE_SERVER_PASSWORD  basic-auth password for the OpenCode API
#   RELAY_TOKEN               bearer the relay requires (generate one)
#   WIREUP_MCP_URL            https://<backend>/api/mcp/http
#   WIREUP_MCP_TOKEN          bearer accepted by /api/mcp/http
#                             (must equal the backend's WIREUP_ACCESS_TOKEN)
# Optional:
#   RELAY_MODE                relay (default: rotate free models) | direct
#   PORT                      public port (hosts inject it; default 10000)
#   OPENCODE_VERSION          OpenCode release for the fallback installer (default 2.2.5)
#   RELAY_MODELS / RELAY_DISABLE_MODELS   pin or trim the free-model rotation
set -uo pipefail

# A missing variable is a configuration mistake, not a reason to crash-loop a
# free instance: the box boots, /health reports the relay as unconfigured
# (configured: 0) and the chat panel says so. Set the variable and redeploy.
missing=""
for required in OPENCODE_API_KEY OPENCODE_SERVER_PASSWORD RELAY_TOKEN WIREUP_MCP_URL; do
  if [ -z "${!required:-}" ]; then
    echo "!! ${required} is not set; /health will report the box as unconfigured." >&2
    missing="${missing} ${required}"
  fi
done
if [ -n "${missing}" ]; then
  echo "!! Missing:${missing} — add them in the service's Environment tab, then redeploy." >&2
fi

PORT="${PORT:-10000}"
OPENCODE_PORT="${OPENCODE_PORT:-4096}"

# The relay owns the public port and proxies everything else to OpenCode.
export GATEWAY_UPSTREAM="http://127.0.0.1:${OPENCODE_PORT}"
export RELAY_HOST="0.0.0.0"
export RELAY_PORT="${PORT}"
export RELAY_STATE_PATH="${RELAY_STATE_PATH:-/tmp/relay-state.json}"
export RELAY_BASE="${RELAY_BASE:-http://127.0.0.1:${PORT}}"
export OPENCODE_PORT

# OpenCode's free models answer FreeUsageLimitError to anything that is not the
# OpenCode client, so a relay cannot spend them. direct mode lets OpenCode call
# them itself (they work there) at the cost of automatic switching.
RELAY_MODE="${RELAY_MODE:-relay}"
case "${RELAY_MODE}" in
  direct)
    export OPENCODE_MODEL="${OPENCODE_MODEL:-opencode/big-pickle}"
    echo "RELAY_MODE=direct: OpenCode talks to its own free models; automatic model switching is OFF"
    ;;
  *)
    RELAY_MODE="relay"
    export OPENCODE_MODEL="${OPENCODE_MODEL:-wireup-relay/auto}"
    ;;
esac
export RELAY_MODE

# Project config wins over ~/.config/opencode/opencode.jsonc, so the file must
# live in the working directory of `opencode serve`.
mkdir -p /app
cp "$(dirname "$0")/opencode.jsonc" /app/opencode.json 2>/dev/null || true
cd /app

if ! command -v opencode >/dev/null 2>&1; then
  installer="$(dirname "$0")/install-opencode.sh"
  if [ ! -x "$installer" ]; then
    installer="$(command -v install-opencode || true)"
  fi
  if [ -n "$installer" ] && [ -x "$installer" ]; then
    "$installer"
  else
    echo "!! opencode is missing and its release installer is unavailable" >&2
    exit 1
  fi
fi

port_open() {
  python3 -c 'import socket,sys; socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=1).close()' "$1" 2>/dev/null
}

# OpenCode stays on loopback: only the relay is reachable from outside.
# Emit WARN/ERROR logs to stderr so provider, auth, or MCP errors are visible in Render logs.
export OPENCODE_LOG_LEVEL="${OPENCODE_LOG_LEVEL:-WARN}"
opencode serve --hostname 127.0.0.1 --port "${OPENCODE_PORT}" --print-logs &
opencode_pid=$!

cleanup() { kill "${opencode_pid}" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

# Wait for OpenCode before opening the public port, so the first request (the
# host's health check, the panel, or a prompt) lands on a booted server rather
# than a 502. Bounded: if it never answers, start the relay anyway and let
# /health say opencode.reachable = false instead of the service looking "live"
# while being useless.
ready=0
for _ in $(seq 1 60); do
  if ! kill -0 "${opencode_pid}" 2>/dev/null; then
    echo "!! opencode exited during startup; starting the relay anyway" >&2
    break
  fi
  if port_open "${OPENCODE_PORT}"; then
    echo "opencode is accepting connections on 127.0.0.1:${OPENCODE_PORT}"
    ready=1
    break
  fi
  sleep 1
done
if [ "${ready}" -ne 1 ]; then
  echo "!! opencode did not answer within 60s; starting the relay anyway" >&2
fi

# Foreground: the relay is what the host health-checks and the browser hits.
exec python3 -m relay.run
