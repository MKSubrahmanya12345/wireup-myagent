#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# The backend now lives in this repo (backend/), so the default source is the
# repo root itself. WIREUP_BACKEND_SRC can still point at an external checkout.
BACKEND_SRC="${WIREUP_BACKEND_SRC:-$ROOT}"
OUT="${WIREUP_INSTALLER_OUT:-$ROOT/release/installer}"
WORK="$OUT/stage"
ARCHIVE="$OUT/wireup-linux-mint-installer.tar.gz"

log() { printf '\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m%s\033[0m\n' "$*" >&2; }
fail() { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
link_or_copy() { cp -al "$1" "$2" 2>/dev/null || cp -a "$1" "$2"; }

command -v python3 >/dev/null 2>&1 || fail 'python3 is required to build the installer bundle.'
[[ -d "$ROOT/frontend" ]] || fail "Missing frontend at $ROOT/frontend"
[[ -d "$BACKEND_SRC/backend" ]] || fail "Missing backend source at $BACKEND_SRC/backend"
[[ -f "$ROOT/node_modules/.bin/electron-builder" ]] || fail 'Run npm install in wireup-mcp first.'

# Desktop builds use the local agent on 127.0.0.1:4097 at runtime. An explicit
# VITE_AGENT_BASE_URL still overrides that for a hosted-agent build.
export VITE_AGENT_BASE_URL="${VITE_AGENT_BASE_URL:-}"
unset VITE_AGENT_TOKEN || true

if [[ "${WIREUP_SKIP_BUILD:-0}" == '1' ]]; then
  [[ -f "$ROOT/frontend/dist/index.html" ]] || fail 'Missing frontend/dist; build it first.'
  [[ -x "$ROOT/release/linux-unpacked/wireup-mcp" ]] || fail 'Missing release/linux-unpacked/wireup-mcp; build it first.'
  log 'Reusing existing frontend and Electron builds'
else
  log 'Building the packaged frontend'
  npm --prefix "$ROOT/frontend" run build

  log 'Building the Electron linux-unpacked app'
  (
    cd "$ROOT"
    ./node_modules/.bin/electron-builder \
      --config electron/builder.config.cjs \
      --linux dir \
      --x64 \
      --publish never
  )
fi

[[ -x "$ROOT/release/linux-unpacked/wireup-mcp" ]] || fail 'electron-builder did not produce release/linux-unpacked/wireup-mcp'

log "Staging the installer in $WORK"
rm -rf "$WORK"
mkdir -p \
  "$WORK/payload/app" \
  "$WORK/payload/bin" \
  "$WORK/payload/qemu" \
  "$WORK/payload/wheels" \
  "$WORK/payload/resources/arduino15" \
  "$WORK/payload/python/backend/data/hardware" \
  "$WORK/payload/python/frontend/public" \
  "$WORK/installer-app"

# Hardlinks keep the stage small; tar still writes full file contents.
cp -al "$ROOT/release/linux-unpacked/." "$WORK/payload/app/"
chmod +x "$WORK/payload/app/wireup-mcp"

log 'Staging the Python backend source (without local projects or caches)'
cp -a "$BACKEND_SRC/backend/"*.py "$WORK/payload/python/backend/"
cp -a "$BACKEND_SRC/backend/requirements.txt" "$WORK/payload/python/backend/"
cp -a "$BACKEND_SRC/backend/wireup" "$WORK/payload/python/backend/"
cp -a "$BACKEND_SRC/backend/catalog" "$WORK/payload/python/backend/"
cp -a "$BACKEND_SRC/backend/templates" "$WORK/payload/python/backend/"
cp -a "$BACKEND_SRC/backend/migrations" "$WORK/payload/python/backend/"
# The local LangGraph agent runs beside the backend and shares its interpreter.
mkdir -p "$WORK/payload/python/langgraph-agent"
cp -a "$ROOT/langgraph-agent/lgraph_agent" "$WORK/payload/python/langgraph-agent/"
cp -a "$ROOT/langgraph-agent/requirements.txt" "$WORK/payload/python/langgraph-agent/"
# Optional model credentials / relay config. The release workflow creates this
# file from the AGENT_ENV_FILE secret so downloaded installers can reach a model
# without the user configuring anything.
if [[ -f "$ROOT/langgraph-agent/.env" ]]; then
  cp -a "$ROOT/langgraph-agent/.env" "$WORK/payload/python/langgraph-agent/.env"
fi
# The backend catalog resolves this file from ROOT/frontend/public in the
# installed layout (vendor/ is not shipped there). Without it the backend
# fails at import with "Unknown component type ...".
cp -a "$BACKEND_SRC/frontend/public/components-metadata.json" "$WORK/payload/python/frontend/public/"
# Optional: sample-project thumbnails (backend tolerates their absence).
if [[ -d "$BACKEND_SRC/frontend/public/example-thumbnails" ]]; then
  cp -a "$BACKEND_SRC/frontend/public/example-thumbnails" "$WORK/payload/python/frontend/public/"
fi
find "$WORK/payload/python" -type d -name __pycache__ -prune -exec rm -rf {} +

log 'Staging bundled command-line tools'
arduino_cli="${WIREUP_ARDUINO_CLI:-$(command -v arduino-cli || true)}"
opencode_bin="${WIREUP_OPENCODE:-$(command -v opencode || true)}"
[[ -n "$arduino_cli" && -e "$arduino_cli" ]] || fail 'arduino-cli not found; set WIREUP_ARDUINO_CLI.'
[[ -n "$opencode_bin" && -e "$opencode_bin" ]] || fail 'opencode not found; set WIREUP_OPENCODE.'
link_or_copy "$(readlink -f "$arduino_cli")" "$WORK/payload/bin/arduino-cli"
link_or_copy "$(readlink -f "$opencode_bin")" "$WORK/payload/bin/opencode"
chmod 0755 "$WORK/payload/bin/arduino-cli" "$WORK/payload/bin/opencode"

qemu_bin="${WIREUP_QEMU_XTENSA:-$(command -v qemu-system-xtensa || true)}"
if [[ -n "$qemu_bin" && -e "$qemu_bin" ]]; then
  cp -L "$qemu_bin" "$WORK/payload/qemu/qemu-system-xtensa"
  chmod 0755 "$WORK/payload/qemu/qemu-system-xtensa"
else
  warn 'qemu-system-xtensa not found; classic ESP32 simulation will use the user-installed package.'
fi

log 'Staging Arduino package indexes'
arduino_home="${WIREUP_ARDUINO_DATA:-$HOME/.arduino15}"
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
    cp -a "$arduino_home/$name" "$WORK/payload/resources/arduino15/"
  fi
done
if [[ "${WIREUP_BUNDLE_ARDUINO_PACKAGES:-0}" == '1' && -d "$arduino_home/packages" ]]; then
  cp -a "$arduino_home/packages" "$WORK/payload/resources/arduino15/"
else
  warn 'Arduino cores/libraries are not bundled (would add gigabytes); the installer fetches missing ones.'
fi

log 'Building the Python wheelhouse'
if [[ -n "${WIREUP_WHEELS_DIR:-}" ]]; then
  cp -a "$WIREUP_WHEELS_DIR/." "$WORK/payload/wheels/"
else
  python3 -m pip download \
    --disable-pip-version-check \
    -r "$WORK/payload/python/backend/requirements.txt" \
    -r "$WORK/payload/python/langgraph-agent/requirements.txt" \
    -d "$WORK/payload/wheels"
fi

# Ship a ready-to-use virtualenv so the installer can skip venv creation and
# pip entirely on machines with a matching Python 3.x. The installer rewrites
# absolute shebangs/symlinks after copying it into the user's install dir.
log 'Building the preinstalled Python environment'
venv_dir="$WORK/payload/python-env"
rm -rf "$venv_dir"
python3 -m venv "$venv_dir"
venv_python="$venv_dir/bin/python"
if ! "$venv_python" -m pip install \
  --disable-pip-version-check \
  --no-index \
  --find-links "$WORK/payload/wheels" \
  -r "$WORK/payload/python/backend/requirements.txt" \
  -r "$WORK/payload/python/langgraph-agent/requirements.txt"
then
  warn 'Bundled wheelhouse was incomplete; retrying the venv build from PyPI.'
  "$venv_python" -m pip install \
    --disable-pip-version-check \
    -r "$WORK/payload/python/backend/requirements.txt" \
    -r "$WORK/payload/python/langgraph-agent/requirements.txt"
fi
find "$venv_dir" -type d -name __pycache__ -prune -exec rm -rf {} +

log 'Copying the installer UI'
cp "$ROOT/installer/installer.cjs" "$WORK/installer-app/"
cp "$ROOT/installer/installer-ipc.cjs" "$WORK/installer-app/"
cp "$ROOT/installer/main.cjs" "$WORK/installer-app/"
cp "$ROOT/installer/preload.cjs" "$WORK/installer-app/"
cp "$ROOT/installer/package.json" "$WORK/installer-app/"
cp "$ROOT/installer/index.html" "$WORK/installer-app/"
cp "$ROOT/installer/styles.css" "$WORK/installer-app/"
cp "$ROOT/installer/renderer.js" "$WORK/installer-app/"
if [[ -d "$ROOT/installer/assets" ]]; then
  cp -a "$ROOT/installer/assets" "$WORK/installer-app/"
fi
cp "$ROOT/installer/install.sh" "$WORK/install.sh"
chmod 0755 "$WORK/install.sh"

cat > "$WORK/README.txt" <<'EOF'
WireUp for Linux Mint
=====================

1. Extract this archive.
2. Run ./install.sh.
3. In the installer window, choose:
   - where the application is installed
   - where WireUp projects are stored
   - where local user data is stored
4. Click Start installation and watch the live log.
5. Click Launch WireUp when the installer finishes.

No sudo is required for the default per-user locations. If system packages or
serial access are missing, the installer asks for administrator permission and
tells you when a logout/login is needed.
EOF

if [[ "${WIREUP_STAGE_ONLY:-0}" == '1' ]]; then
  log "Installer stage ready at $WORK"
  exit 0
fi

log 'Creating the tar.gz'
mkdir -p "$OUT"
rm -f "$ARCHIVE"
tar -czf "$ARCHIVE" -C "$WORK" README.txt install.sh installer-app payload

log 'Wrapping the archive in a single executable installer'
bash "$ROOT/scripts/build-self-extracting-installer.sh" "$ARCHIVE" "$OUT/WireUp-Installer"

log 'Building the in-app update bundle and release manifest'
APP_VERSION="$(node -p "require('$ROOT/package.json').version")"
python3 "$ROOT/scripts/build_update.py" \
  --platform linux \
  --version "$APP_VERSION" \
  --stage "$WORK/payload" \
  --out "$OUT" \
  --tag "${WIREUP_RELEASE_TAG:-v$APP_VERSION}"

if [[ "${WIREUP_KEEP_STAGE:-0}" == '1' || "${WIREUP_STAGE_ONLY:-0}" == '1' ]]; then
  log "Stage kept at $WORK"
else
  rm -rf "$WORK"
fi

printf '\n'
du -sh "$ROOT/release/linux-unpacked" "$ARCHIVE" 2>/dev/null || true
printf '\nInstaller ready: %s\n' "$ARCHIVE"
