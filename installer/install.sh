#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ELECTRON="$HERE/payload/app/wireup-mcp"

if [[ ! -x "$ELECTRON" ]]; then
  printf 'WireUp installer is incomplete: %s is missing or not executable.\n' "$ELECTRON" >&2
  exit 1
fi

# A packaged Electron app ignores a path argument, so pass the installer UI
# location through env and let electron/main.cjs host it in --installer mode.
export WIREUP_INSTALLER_DIR="$HERE/installer-app"
exec "$ELECTRON" --no-sandbox --installer
