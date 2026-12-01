# wireup-mcp

Self-contained WireUp 2D hardware simulator: React/Vite frontend, Python backend and
Electron desktop shell in one repo. No other checkout is required.

## Layout

- `frontend/` — minimal React/Vite 2D simulator (project picker + circuit workspace + serial plotter)
- `frontend/public/` — only the static assets the 2D runtime fetches: `boards/`, `component-svgs/`, `component-previews/`, `esp-emulator/`, `firmware/`, `bus-chips/`, `fonts/`, `components-metadata.json`
- `backend/` — FastAPI backend: projects, compilation, simulation, MCP tools
- `deployment/` — Docker/compose configs for optional split agent, compiler and simulator services
- `vendor/velxio/` — pinned simulator/parts sources restored from git `HEAD`
- `opencode.jsonc` — V2 config: the WireUp MCP server served by this repo's backend

## Run

```bash
npm install                 # root dev deps (electron-builder, concurrently, wait-on)
npm run backend             # creates .venv, installs backend/requirements.txt, serves :8000
cd frontend && npm install && npm run dev
```

`npm run dev:all` starts the backend and Vite together. The launch script creates an
ignored `.venv` and defaults `DATABASE_URL` to a SQLite file in ignored `backend/data/`,
so a fresh clone needs no external database. Copy `.env.example` to `.env` to override
the port, database, auth or the optional split services.

Vite proxies `/api` and runtime WebSockets to `http://127.0.0.1:8000`. The backend owns
projects, compilation and simulation; the frontend is only the 2D surface.

## Electron (desktop)

The Electron window ensures a backend on `127.0.0.1:${BACKEND_PORT:-8000}` before loading: it reuses one that is already running, otherwise starts one from the repo `.venv` (dev), the installer layout, or a venv under Electron's user data (bare dist). A missing venv is created from `backend/requirements.txt` (offline wheels when bundled).

```bash
npm install                 # root dev dependencies: electron, electron-builder, concurrently, wait-on
npm run electron:dev        # Vite dev server on 5173 + Electron (backend auto-starts)
npm run electron            # Electron only (expects the dev server on 5173)
npm run electron:build      # build frontend, then run Electron in packaged mode locally
npm run desktop:dist        # build frontend and produce installers in release/
```

Browser dev is unchanged (`npm --prefix frontend run dev`). Packaged builds do not use
`file://`: a loopback-only server serves `frontend/dist` with BrowserRouter history
fallback and proxies `/api*` (including WebSocket upgrades) to the backend. The
ESP Wi-Fi and Android bridge endpoints that Vite serves in dev are hosted by that
same loopback server in the installed app, so those panels keep working. If the
backend health check fails, the window shows a retry page instead of a broken app.
See `DESKTOP_PARITY.md` for the browser → Windows/Linux release mapping.

Project files are shown in two places: a compact picker docked under the catalog, and a
full viewer beside the simulator. Both read real files from `~/wireup-projects`
(or `WIREUP_PROJECTS_DIR`) through a dev-only Vite middleware. The catalog/files split is
resizable with its horizontal divider, and the simulator/file-viewer split is resizable
with the vertical divider. Drag freely — there is no snap-to-close; use the close/reopen
buttons to remove or restore panels. Layout is persisted in `localStorage`. The viewer uses
VSCode-dark syntax colors and line numbers for Arduino/C++, Markdown, JSON, TypeScript,
YAML, CSS and shell files. The viewer is an inline editor: type directly in the file and
press **Ctrl+S** (or Cmd+S) to write it back to disk. Unsaved changes are marked in the
header and are included by Compile. When an Arduino/C++ file is open in the viewer, the
site's **Compile** button saves that exact buffer to the canonical backend firmware before
compiling, so running the compiled artifact uses the real file you were editing.

## Real ESP Wi-Fi in simulation (Linux only)

WireUp handles the network setup itself. Press **Run**: the site reads the
sketch's `WIFI_SSID` / `WIFI_PASSWORD`, applies them to the simulated AP, starts
a local TAP/NAT bridge, saves and compiles stale firmware, then boots the
emulator. No manual daemon command, checkbox, bridge-status check or separate
Compile step is required.

The automatic bridge uses `unshare --user --map-root-user --net` plus
`slirp4netns` to attach `tap-wireup` in an unprivileged user/network namespace.
The guest gets `10.13.37.15` from WireUp's DHCP reply; slirp4netns performs real
host NAT, DNS and TCP/TLS relay. Vite owns the host-visible WebSocket at
`/esp-wifi-bridge` (outside the backend `/api` proxy), starts it through
`/api/esp-wifi-bridge/start`, and reports state through
`/api/esp-wifi-bridge/status`. No DHCP, DNS or HTTP
response is fabricated — the guest firmware talks to the real endpoints.

Requirements: Python 3, `/dev/net/tun`, `unshare` and `slirp4netns`. No sudo is
needed. Override defaults with `ESP_WIFI_BRIDGE_TAP`, `ESP_WIFI_BRIDGE_NET`,
`ESP_WIFI_BRIDGE_GATEWAY`, `ESP_WIFI_BRIDGE_DNS` and `ESP_WIFI_BRIDGE_GUEST`.
The older privileged daemon (`scripts/esp-wifi-bridge.py`, TCP port 8787) is
still detected automatically if you already run it.

## MCP

`opencode.jsonc` registers `wireup` as a remote Streamable HTTP server at
`http://127.0.0.1:8000/api/mcp/http` with `oauth: false`. Loopback connections are
allowed without a token; the tool catalog is discovered from the site (51 tools at
last check). No `wireup-agent` / Electron studio MCP is configured here.

For a hosted backend, export `WIREUP_MCP_TOKEN` and add this header to the server:

```jsonc
"headers": { "Authorization": "Bearer {env:WIREUP_MCP_TOKEN}" }
```

## Hosted account gate (Render)

`render.yaml` deploys **one slim service that only verifies accounts**. It has
no WireUp backend, no MCP tools, no arduino-cli, and no model credentials; it
exposes `/login`, `/admin`, `/api/login`, and `/api/me` from
`langgraph-agent/lgraph_agent/auth_gate.py` at
`https://wireup-agent.onrender.com`. The administrator approves accounts in
`/admin`. See `RENDER_DEPLOYMENT.md` and `langgraph-agent/README.md`.

Everything else — backend, agent, tools, arduino-cli, projects, database —
runs on the user's machine. The local agent forwards credentials to this gate
once, mints its own signed cookie, and re-checks `/api/me` every ~2 minutes so
a disabled account stops working while a hosted outage never locks anyone out.

## Releases

Push a version tag (e.g. `v0.1.0`) or run either workflow manually from the
Actions tab. Both workflows attach their assets to the **same release tag**
(e.g. `v0.1.0`), so one Releases page has every installer:

- **Windows** (`release-windows.yml`): `WireUp-Windows-Installer-x64.zip` —
  extract it and run `WireUp Installer.exe` (or `Install WireUp.cmd`). The
  installer bundles the Electron app, Python runtime, backend, Arduino CLI
  and OpenCode CLI.
- **Linux** (`release-linux.yml`): `wireup-linux-mint-installer.tar.gz` —
  extract it and run `./install.sh`. Same bundled payload for Linux.
- **Linux double-click** (`release-linux.yml`):
  `wireup-installer_1.0.0_amd64.deb` — download it, double-click it, and the
  graphical installer opens in the background. No terminal is shown; the
  package manager asks for your password.

Both workflows build from this repo only (the backend is in-repo under
`backend/`); no separate backend checkout is needed. Installed launchers run the
LangGraph agent locally on `127.0.0.1:4097` beside the local backend and use the
hosted `https://wireup-agent.onrender.com` **only** to verify email/password
accounts and admin approval — no tools, projects, or model calls happen there.

Each release also publishes a small `wireup-update-<platform>` bundle and an
`update-manifest-<platform>.json`. The installed app's **Update** button checks
that manifest, verifies the download, applies frontend/backend/agent code, and
relaunches automatically — users never need to download a new installer. See
`UPDATES.md` for the full release workflow.
