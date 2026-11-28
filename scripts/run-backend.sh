#!/usr/bin/env bash
set -euo pipefail

# Launch the in-repo WireUp backend from a clean checkout.
# Creates a local virtualenv, installs backend/requirements.txt on first run,
# and defaults to a SQLite database so no external Postgres is required.

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

VENV="${WIREUP_VENV:-$ROOT/.venv}"
REQ="$ROOT/backend/requirements.txt"
STAMP="$VENV/.wireup-backend-reqs"
PORT="${BACKEND_PORT:-8000}"
HOST="${WIREUP_HOST:-127.0.0.1}"

if [[ ! -x "$VENV/bin/python" ]]; then
  python3 -m venv "$VENV"
fi

if [[ ! -f "$STAMP" ]] || ! cmp -s "$REQ" "$STAMP"; then
  "$VENV/bin/python" -m pip install -r "$REQ"
  cp "$REQ" "$STAMP"
fi

# Respect an explicit DATABASE_URL from the shell or .env; otherwise use a
# local SQLite file under the gitignored backend/data directory.
if [[ -z "${DATABASE_URL:-}" ]] && ! grep -q '^DATABASE_URL=' "$ROOT/.env" 2>/dev/null; then
  mkdir -p "$ROOT/backend/data"
  export DATABASE_URL="sqlite+aiosqlite:///$ROOT/backend/data/wireup-local.db"
fi

export BACKEND_PORT="$PORT"
export WIREUP_HOST="$HOST"

exec "$VENV/bin/python" -m backend.run
