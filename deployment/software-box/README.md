# WireUp Software Box (`deployment/software-box/`)

One isolated Docker computer-interface container — modeled directly on `deployment/agent-box/` — where **OpenCode** writes, executes, tests, and supervises live full-stack software built inside **WireUp project workspaces (`/project/:projectId`)** and hosted on **`/apps/:slug`**:

- **OpenCode Computer-Interface Execution (`POST /apps/{id}/exec`):** OpenCode also has its own native shell, but that shell lives in the agent box and cannot see a project's software workspace. So for project software it executes shell, `python3`, `pytest`, `node`, and `sqlite3` commands inside the isolated Software Box via MCP (`run_software_command`), with platform secrets scrubbed from child environments and any generated/modified source files synced back to the project automatically.
- **Multi-Runtime Backend Supervisor (`POST /apps/{id}/server`, `PUT /apps/{id}/deploy`):** Supervises FastAPI/ASGI (`server.py` / `app.py`), Flask/standalone Python HTTP servers, Node.js servers (`server.js` / `server.mjs` listening on `process.env.PORT`), or custom `start_command` processes on loopback ports (`127.0.0.1:<port>`), captures `stdout`/`stderr` ring-buffer logs, and reaps idle processes after 15 minutes so a 512 MB Render Free container stays snappy.
- **Live HTTP Proxy & Optional SQLite Telemetry (`POST /apps/{id}/proxy`):** Proxies live HTTP calls from `window.wireup` / `fetch('/api/...')` and OpenCode's `request_software_endpoint` tool, with an optional built-in SQLite time-series store (`/api/telemetry`) when the user hasn't written a custom `/api/telemetry` handler.
- **Seamless Local Fallback:** If `SOFTWARE_BOX_URL` is not yet configured on `wireup-backend`, `wireup-backend` automatically runs the exact same `LocalSoftwareRunner` in-process so every full-stack app and OpenCode tool works immediately in local dev and single-box setups.

```text
OpenCode (agent-box, native tools unrestricted)
  └─ MCP: write/edit_software_file, run_software_command,
          manage_software_server, request_software_endpoint
       │
       ▼
wireup-backend (Render) ──► Bearer $SOFTWARE_BOX_TOKEN ──► wireup-software-box (Render)
  ▲                                                          ├── POST /apps/<id>/exec (Python/Node/SQLite/pytest)
  │ HTTPS (/proxy)                                           ├── POST /apps/<id>/server (start/restart/stop/logs)
Browser (/project/:id or /apps/:slug)                         └── 127.0.0.1:<port> (server.py / app.py / server.js)
```

---

## Render Hosting Instructions (5 Minutes)

### Step 1: Generate a Shared Token

Run locally in any terminal:

```bash
python3 -c "import secrets; print('SOFTWARE_BOX_TOKEN=' + secrets.token_urlsafe(36))"
```

### Step 2: Create the Render Web Service

1. Open [Render Dashboard](https://dashboard.render.com) → **New +** → **Web Service** → select your `wireup` GitHub repo.
2. Fill in the service settings:
   - **Name:** `wireup-software-box`
   - **Language / Runtime:** `Docker`
   - **Branch:** `main`
   - **Root Directory:** *(leave blank — repo root)*
   - **Dockerfile Path:** `deployment/software-box/Dockerfile`
   - **Docker Build Context Directory:** `.`
   - **Instance Type:** `Free` (or `Starter` if you want zero cold-start spin-down)
3. Under **Advanced** → **Health Check Path**, set:
   ```text
   /health
   ```
   *(Just like `agent-box`, `/health` always returns `200 OK` without auth so Render never crash-loops while you configure environment variables.)*
4. Add **1 Environment Variable** on `wireup-software-box`:

   | Variable | Value |
   |---|---|
   | `SOFTWARE_BOX_TOKEN` | Paste the secret generated in Step 1 |

5. Click **Deploy Web Service** and copy its public URL (e.g. `https://wireup-software-box.onrender.com`).

### Step 3: Connect `wireup-backend` to `wireup-software-box`

Open your existing **`wireup-backend`** service on Render → **Environment** → add:

| Variable | Value |
|---|---|
| `SOFTWARE_BOX_URL` | `https://wireup-software-box.onrender.com` *(no trailing slash)* |
| `SOFTWARE_BOX_TOKEN` | Exact same secret from Step 1 |

Save changes so `wireup-backend` redeploys.

### Step 4: Verify Health

```bash
curl -s https://wireup-software-box.onrender.com/health
# -> {"ok":true,"mode":"local","running_apps":0,"apps":[],"service":"wireup-software-box","token_configured":true}
```

OpenCode's `run_software_command`, `manage_software_server`, `request_software_endpoint`, `verify_fullstack`, and live `/project` + `/apps/:slug` previews will now execute inside `wireup-software-box`!
