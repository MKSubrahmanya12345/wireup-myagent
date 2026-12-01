#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# The backend now lives in this repo (backend/), so the default source is the
# repo root itself. WIREUP_BACKEND_SRC can still point at an external checkout.
BACKEND_SRC="${WIREUP_BACKEND_SRC:-$ROOT}"
OUT_DIR="${WIREUP_INSTALLER_OUT:-$ROOT/release}"
WORK="${WIREUP_WIN_WORK:-$ROOT/build/windows-installer}"
STAGE="$WORK/stage"
PAYLOAD="$STAGE/payload"
BUNDLE="$WORK/bundle/WireUp-Windows-Installer"
ARCHIVE="$OUT_DIR/WireUp-Windows-Installer-x64.zip"

if command -v cygpath >/dev/null 2>&1; then
  BACKEND_SRC="$(cygpath -u "$BACKEND_SRC")"
  OUT_DIR="$(cygpath -u "$OUT_DIR")"
  WORK="$(cygpath -u "$WORK")"
  STAGE="$(cygpath -u "$STAGE")"
  PAYLOAD="$(cygpath -u "$PAYLOAD")"
  BUNDLE="$(cygpath -u "$BUNDLE")"
  ARCHIVE="$(cygpath -u "$ARCHIVE")"
  if [[ -n "${WIREUP_WHEELS_DIR:-}" ]]; then
    WIREUP_WHEELS_DIR="$(cygpath -u "$WIREUP_WHEELS_DIR")"
  fi
fi

PYTHON_VERSION="${WIREUP_PYTHON_VERSION:-3.12.10}"
ARDUINO_VERSION="${WIREUP_ARDUINO_VERSION:-1.6.0}"
OPENCODE_VERSION="${WIREUP_OPENCODE_VERSION:-2.2.3}"

ARDUINO_URL="${WIREUP_ARDUINO_URL:-https://github.com/arduino/arduino-cli/releases/download/v${ARDUINO_VERSION}/arduino-cli_${ARDUINO_VERSION}_Windows_64bit.zip}"
OPENCODE_URL="${WIREUP_OPENCODE_URL:-https://github.com/anomalyco/opencode/releases/download/v${OPENCODE_VERSION}/opencode-windows-x64.zip}"
PYTHON_URL="${WIREUP_PYTHON_URL:-https://www.python.org/ftp/python/${PYTHON_VERSION}/python-${PYTHON_VERSION}-embed-amd64.zip}"
GET_PIP_URL="${WIREUP_GET_PIP_URL:-https://bootstrap.pypa.io/get-pip.py}"

log() { printf '\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m%s\033[0m\n' "$*" >&2; }
fail() { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

if command -v python >/dev/null 2>&1; then
  BUILD_PYTHON="${WIREUP_BUILD_PYTHON:-python}"
else
  BUILD_PYTHON="${WIREUP_BUILD_PYTHON:-python3}"
fi

download() {
  curl -fL --retry 3 --retry-delay 2 "$1" -o "$2"
}

extract_zip() {
  "$BUILD_PYTHON" -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])' "$1" "$2"
}

to_win_path() {
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -w "$1"
  else
    printf '%s' "$1"
  fi
}

find_one() {
  find "$1" -type f -iname "$2" -print -quit
}

command -v node >/dev/null 2>&1 || fail 'node is required to build the installer.'
command -v npm >/dev/null 2>&1 || fail 'npm is required to build the installer.'
command -v curl >/dev/null 2>&1 || fail 'curl is required to build the installer.'

# Desktop builds use the local agent on 127.0.0.1:4097 at runtime. An explicit
# VITE_AGENT_BASE_URL still overrides that for a hosted-agent build.
export VITE_AGENT_BASE_URL="${VITE_AGENT_BASE_URL:-}"
unset VITE_AGENT_TOKEN || true
command -v "$BUILD_PYTHON" >/dev/null 2>&1 || fail 'python is required to build the installer.'
[[ -d "$ROOT/frontend" ]] || fail "Missing frontend at $ROOT/frontend"
[[ -d "$BACKEND_SRC/backend" ]] || fail "Missing backend source at $BACKEND_SRC/backend"
[[ -f "$ROOT/node_modules/.bin/electron-builder" ]] || fail 'Run npm install in wireup-mcp first.'

log "Building Windows installer in $WORK"
rm -rf "$WORK"
mkdir -p \
  "$PAYLOAD/app" \
  "$PAYLOAD/bin" \
  "$PAYLOAD/wheels" \
  "$PAYLOAD/python-runtime" \
  "$PAYLOAD/resources/arduino15" \
  "$PAYLOAD/python/backend/data/hardware" \
  "$PAYLOAD/python/frontend/public"

log 'Building the packaged frontend'
npm --prefix "$ROOT/frontend" run build

log 'Building the Windows WireUp desktop app'
rm -rf "$ROOT/release/win-unpacked"
(
  cd "$ROOT"
  ./node_modules/.bin/electron-builder \
    --config electron/builder.config.cjs \
    --win dir \
    --x64 \
    --publish never
)
[[ -f "$ROOT/release/win-unpacked/wireup-mcp.exe" ]] || fail 'electron-builder did not produce release/win-unpacked/wireup-mcp.exe'
cp -a "$ROOT/release/win-unpacked/." "$PAYLOAD/app/"

log 'Staging the Python backend source (without local projects or caches)'
cp -a "$BACKEND_SRC/backend/"*.py "$PAYLOAD/python/backend/"
cp -a "$BACKEND_SRC/backend/requirements.txt" "$PAYLOAD/python/backend/"
cp -a "$BACKEND_SRC/backend/wireup" "$PAYLOAD/python/backend/"
cp -a "$BACKEND_SRC/backend/catalog" "$PAYLOAD/python/backend/"
cp -a "$BACKEND_SRC/backend/templates" "$PAYLOAD/python/backend/"
cp -a "$BACKEND_SRC/backend/migrations" "$PAYLOAD/python/backend/"
# Local agent source shares the bundled Python environment.
mkdir -p "$PAYLOAD/python/langgraph-agent"
cp -a "$ROOT/langgraph-agent/lgraph_agent" "$PAYLOAD/python/langgraph-agent/"
cp -a "$ROOT/langgraph-agent/requirements.txt" "$PAYLOAD/python/langgraph-agent/"
# Optional model credentials / relay config. The release workflow creates this
# file from the AGENT_ENV_FILE secret so downloaded installers can reach a model
# without the user configuring anything.
if [[ -f "$ROOT/langgraph-agent/.env" ]]; then
  cp -a "$ROOT/langgraph-agent/.env" "$PAYLOAD/python/langgraph-agent/.env"
fi
# The backend resolves this file from ROOT/frontend/public in the installed
# layout. Without it the Windows package falls back to a builtin catalog and
# loses components added after that fallback was defined (same as Linux).
cp -a "$BACKEND_SRC/frontend/public/components-metadata.json" "$PAYLOAD/python/frontend/public/"
# Optional: sample-project thumbnails (backend tolerates their absence).
if [[ -d "$BACKEND_SRC/frontend/public/example-thumbnails" ]]; then
  cp -a "$BACKEND_SRC/frontend/public/example-thumbnails" "$PAYLOAD/python/frontend/public/"
fi
find "$PAYLOAD/python" -type d -name __pycache__ -prune -exec rm -rf {} +

log 'Staging bundled Python runtime'
PYTHON_ZIP="$WORK/python-embed.zip"
download "$PYTHON_URL" "$PYTHON_ZIP"
extract_zip "$PYTHON_ZIP" "$PAYLOAD/python-runtime"
RUNTIME_PYTHON="$PAYLOAD/python-runtime/python.exe"
[[ -f "$RUNTIME_PYTHON" ]] || fail 'Bundled python.exe was not found after extraction.'

PTH_FILE="$(find "$PAYLOAD/python-runtime" -maxdepth 1 -type f -name 'python*._pth' -print -quit)"
if [[ -n "$PTH_FILE" ]]; then
  sed -i 's/^#import site$/import site/' "$PTH_FILE"
  if ! grep -q 'site-packages' "$PTH_FILE"; then
    printf 'Lib\\site-packages\n' >> "$PTH_FILE"
  fi
fi

download "$GET_PIP_URL" "$PAYLOAD/python-runtime/get-pip.py"
"$RUNTIME_PYTHON" "$PAYLOAD/python-runtime/get-pip.py" --no-warn-script-location

log 'Building the Windows Python wheelhouse'
if [[ -n "${WIREUP_WHEELS_DIR:-}" ]]; then
  cp -a "$WIREUP_WHEELS_DIR/." "$PAYLOAD/wheels/"
else
  "$RUNTIME_PYTHON" -m pip download \
    --disable-pip-version-check \
    -r "$PAYLOAD/python/backend/requirements.txt" \
    -r "$PAYLOAD/python/langgraph-agent/requirements.txt" \
    -d "$PAYLOAD/wheels"
fi

log 'Staging Arduino CLI'
if [[ -n "${WIREUP_ARDUINO_EXE:-}" ]]; then
  cp -a "$WIREUP_ARDUINO_EXE" "$PAYLOAD/bin/arduino-cli.exe"
else
  ARDUINO_ZIP="$WORK/arduino-cli.zip"
  ARDUINO_DIR="$WORK/arduino-cli"
  download "$ARDUINO_URL" "$ARDUINO_ZIP"
  mkdir -p "$ARDUINO_DIR"
  extract_zip "$ARDUINO_ZIP" "$ARDUINO_DIR"
  ARDUINO_EXE="$(find_one "$ARDUINO_DIR" 'arduino-cli.exe')"
  [[ -n "$ARDUINO_EXE" ]] || fail 'arduino-cli.exe was not found in the downloaded archive.'
  cp -a "$ARDUINO_EXE" "$PAYLOAD/bin/arduino-cli.exe"
fi

log 'Staging OpenCode CLI'
if [[ -n "${WIREUP_OPENCODE_EXE:-}" ]]; then
  cp -a "$WIREUP_OPENCODE_EXE" "$PAYLOAD/bin/opencode.exe"
else
  OPENCODE_ZIP="$WORK/opencode.zip"
  OPENCODE_DIR="$WORK/opencode"
  download "$OPENCODE_URL" "$OPENCODE_ZIP"
  mkdir -p "$OPENCODE_DIR"
  extract_zip "$OPENCODE_ZIP" "$OPENCODE_DIR"
  OPENCODE_EXE="$(find_one "$OPENCODE_DIR" 'opencode.exe')"
  [[ -n "$OPENCODE_EXE" ]] || fail 'opencode.exe was not found in the downloaded archive.'
  cp -a "$OPENCODE_EXE" "$PAYLOAD/bin/opencode.exe"
fi

log 'Staging local Arduino package indexes when available'
arduino_home="${WIREUP_ARDUINO_DATA:-${USERPROFILE:-$HOME}/.arduino15}"
for name in \
  arduino-cli.yaml \
  inventory.yaml \
  package_index.json \
  package_index.json.sig \
  library_index.json \
  library_index.json.sig \
  package_esp32_index.json \
  package_rp2040_index.json \
  package_drazzy.com_index.json
do
  if [[ -f "$arduino_home/$name" ]]; then
    cp -a "$arduino_home/$name" "$PAYLOAD/resources/arduino15/"
  fi
done

log 'Building the Windows installer app'
rm -rf "$ROOT/release/installer-windows"
PAYLOAD_WIN="$(to_win_path "$PAYLOAD")"
CONFIG_WIN="$(to_win_path "$ROOT/installer/builder.win.config.cjs")"
WIREUP_WIN_PAYLOAD="$PAYLOAD_WIN" \
  "$ROOT/node_modules/.bin/electron-builder" \
    --config "$CONFIG_WIN" \
    --win dir \
    --x64 \
    --publish never

INSTALLER_EXE="$ROOT/release/installer-windows/win-unpacked/WireUp Installer.exe"
[[ -f "$INSTALLER_EXE" ]] || fail 'electron-builder did not produce the installer executable.'

log 'Assembling the release folder'
rm -rf "$WORK/bundle"
mkdir -p "$BUNDLE"
cp -a "$ROOT/release/installer-windows/win-unpacked/." "$BUNDLE/"
cat > "$BUNDLE/Install WireUp.cmd" <<'EOF'
@echo off
start "" "%~dp0WireUp Installer.exe"
EOF
cat > "$BUNDLE/README.txt" <<'EOF'
WireUp for Windows
==================

1. Extract the ZIP anywhere.
2. Run "Install WireUp.cmd" (or "WireUp Installer.exe").
3. Choose:
   - where the application is installed
   - where WireUp projects are stored
   - where local user data is stored
4. Click Install WireUp and wait for it to finish.
5. Click Launch WireUp, or open WireUp from the Start menu.

Everything is bundled: the Electron app, Python runtime, Python packages,
Arduino CLI and OpenCode CLI. Arduino cores/libraries are downloaded during
installation when they are missing.
EOF

log 'Creating the release ZIP'
mkdir -p "$OUT_DIR"
rm -f "$ARCHIVE"
POWERSHELL="${WIREUP_POWERSHELL:-powershell.exe}"
if ! command -v "$POWERSHELL" >/dev/null 2>&1; then
  POWERSHELL="powershell"
fi
BUNDLE_WIN="$(to_win_path "$BUNDLE")"
ARCHIVE_WIN="$(to_win_path "$ARCHIVE")"
"$POWERSHELL" -NoProfile -Command \
  "Compress-Archive -LiteralPath '$BUNDLE_WIN' -DestinationPath '$ARCHIVE_WIN' -Force"
[[ -f "$ARCHIVE" ]] || fail 'Compress-Archive did not create the release ZIP.'

log 'Building the in-app update bundle and release manifest'
APP_VERSION="$("$BUILD_PYTHON" -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["version"])' "$ROOT/package.json")"
UPDATE_SCRIPT_WIN="$(to_win_path "$ROOT/scripts/build_update.py")"
STAGE_WIN="$(to_win_path "$PAYLOAD")"
OUT_WIN="$(to_win_path "$OUT_DIR")"
"$BUILD_PYTHON" "$UPDATE_SCRIPT_WIN" \
  --platform windows \
  --version "$APP_VERSION" \
  --stage "$STAGE_WIN" \
  --out "$OUT_WIN" \
  --tag "${WIREUP_RELEASE_TAG:-v$APP_VERSION}"

if [[ "${WIREUP_KEEP_WIN_WORK:-0}" == '1' ]]; then
  log "Work directory kept at $WORK"
else
  rm -rf "$WORK"
fi

du -sh "$ROOT/release/win-unpacked" "$ROOT/release/installer-windows/win-unpacked" "$ARCHIVE" 2>/dev/null || true
printf '\nWindows installer ready: %s\n' "$ARCHIVE"
