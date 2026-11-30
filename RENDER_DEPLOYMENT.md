# Render deployment: the hosted account gate

Render hosts **one small service and nothing else**: the account authority in
`langgraph-agent/lgraph_agent/auth_gate.py`. It answers "are these credentials
valid, and is the account still approved?" and serves the `/admin` page where
the administrator approves, disables, or removes accounts.

It does **not** run the WireUp backend, MCP tools, arduino-cli, the LangGraph
agent, or a model. Every tool, project, compile, and simulation runs on the
user's machine. The hosted container has no code path that can execute one.

| Resource | Purpose | Image |
| --- | --- | --- |
| `wireup-agent` | Email/password verification + admin approval | `langgraph-agent/Dockerfile` (slim gate) |

Use the root `render.yaml` when deploying this monorepo, or
`langgraph-agent/render.yaml` when deploying the agent folder on its own. Both
point at the same gate. The old all-in-one image is kept at
`langgraph-agent/Dockerfile.fullstack` for self-hosting/development only.

## 1. Deploy the Blueprint

1. Push this repo to GitHub.
2. In Render, choose **New → Blueprint** and select the matching `render.yaml`.
3. Fill the `sync: false` values:
   - `AGENT_ADMIN_EMAIL`, `AGENT_ADMIN_PASSWORD`
4. Deploy. Keep the 1 GB disk mounted at `/app/data`; it stores
   `accounts.json` (PBKDF2 password hashes) and the signing secret when the
   platform does not provide `AGENT_ADMIN_SECRET`.
   After deploy, `/health` must report:

   ```json
   {"service": "auth-gate", "auth": "email_password", "tools": 0,
    "mcp": {"connected": false}, "remote_auth_url": null}
   ```

   `tools: 0` and `mcp.connected: false` are correct: the gate is not an app.

## 2. Approve accounts

Open `https://wireup-agent.onrender.com/login` and sign in with
`AGENT_ADMIN_EMAIL` / `AGENT_ADMIN_PASSWORD`. Then open `/admin` to create
accounts, reset passwords, or disable/remove them.

Passwords are stored as PBKDF2 hashes, never cleartext. Disabling an account
takes effect on the user's machine within ~2 minutes (the local agent re-checks
`/api/me`). A hosted outage never locks out an already-approved user, because
the local agent keeps its own signed session.

## 3. How the local agent uses it

The desktop app starts the agent on `127.0.0.1:4097` and sets:

```
WIREUP_MCP_URL=http://127.0.0.1:8000/api/mcp/http
REMOTE_AUTH_URL=https://wireup-agent.onrender.com
```

Sign-in posts to the local agent, which forwards the email/password once to
`/api/login`, receives `{user}`, and mints a local HMAC-signed cookie. Tools and
chat stay on the machine. `WIREUP_MCP_URL` is pinned to loopback by
`config.py`, so a stale env var cannot move tool execution onto the host.

## 4. Keeping the gate warm

`.github/workflows/keepalive.yml` runs on `*/14 * * * *` and pings
`https://wireup-agent.onrender.com/health`. It is an external GitHub Actions
cron, so it works with a manually created Render web service — no Blueprint or
Render cron resource is needed. The gate is tiny, so cold starts only delay the
login page.

`deployment/render/keepalive.crontab` remains as a manual fallback outside
GitHub.
