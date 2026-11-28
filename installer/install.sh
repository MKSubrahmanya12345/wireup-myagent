#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ELECTRON="$HERE/payload/app/wireup-mcp"

if [[ ! -x "$ELECTRON" ]]; then
  printf 'WireUp installer is incomplete: %s is missing or not executable.\n' "$ELECTRON" >&2
  exit 1
fi

exec "$ELECTRON" --no-sandbox "$HERE/installer-app"
