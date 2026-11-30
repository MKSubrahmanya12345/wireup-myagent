# Render deployment: one all-in-one service

Both blueprints create **one** Render web service and **one** Render cron job:

| Resource | Purpose | Image / runtime |
| --- | --- | --- |
| `wireup-agent` | WireUp backend + MCP tools + LangGraph agent with email/password login | `langgraph-agent/Dockerfile` |
| `wireup-keepalive` | Render Cron Job pinging `/health` every 14 minutes | Native Python |

Use the root `render.yaml` when deploying this monorepo, or
`langgraph-agent/render.yaml` when deploying the self-contained agent repo.
Both point at the same all-in-one image.

`start-all.sh` runs the bundled backend on `127.0.0.1:8000` and the agent on
Render's injected `PORT`. It generates a shared `WIREUP_ACCESS_TOKEN` /
`WIREUP_MCP_TOKEN` and points the agent at
`http://127.0.0.1:8000/api/mcp/http`, so the `wireup_*` tools work without a
second service or a public tunnel.

## 1. Deploy the Blueprint

1. Push this repo (or the `langgraph-agent/` repo) to GitHub.
2. In Render, choose **New → Blueprint** and select the matching `render.yaml`.
3. Fill the `sync: false` values:
   - `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`
   - `AGENT_ADMIN_EMAIL`, `AGENT_ADMIN_PASSWORD`
   - `AGENT_ALLOWED_ORIGINS`, e.g. `https://wireup-agent.onrender.com`
   - `WIREUP_ALLOWED_ORIGINS`, e.g. `https://wireup-agent.onrender.com`
4. Deploy. Keep the 1 GB disk mounted at `/app/data`; it stores agent password
   hashes, backend SQLite data, and generated secrets. After deploy, `/health`
   must report `auth: email_password` and `mcp.connected: true`.

The agent defaults to **AWS Bedrock** (`PROVIDER=bedrock`,
`AWS_REGION=us-east-1`, `BEDROCK_DEFAULT_MODEL=moonshotai.kimi-k2.5`). No keys
are baked into the image. If MCP is temporarily unreachable, the agent retries
the connection every 30 seconds.

## 2. Sign in and add accounts

Both apps use the same email/password model and HttpOnly cookie sessions. No
user-facing token is issued or stored in the browser.

- LangGraph agent + tools: open `/login` at the agent origin and sign in with
  `AGENT_ADMIN_EMAIL` / `AGENT_ADMIN_PASSWORD`. Then open `/admin` to create
  accounts for everyone else, reset passwords, or disable/remove accounts.
  The same container's backend serves MCP on loopback, so no separate studio
  account or URL is needed for the agent dock.

Passwords are stored as PBKDF2 hashes (backend bootstrap uses bcrypt) — never
cleartext. Until an account signs in, all agent chat/model endpoints return
`401`. `/login`, `/health` and `/api/info` stay public for the login page and
Render health checks.

For the WireUp launcher dock, set only the agent origin:

```
VITE_AGENT_BASE_URL=https://wireup-agent.onrender.com
```

The dock opens the agent's login page when it receives `401`. Packaged launchers
use a random loopback origin, which is allowed automatically; `AGENT_ALLOWED_ORIGINS`
only needs the hosted origin. `AGENT_COOKIE_SAMESITE=none` and
`AGENT_COOKIE_SECURE=true` are set by the Blueprint so cross-site cookies work.

For API/OpenAI-compatible clients, sign in first with a cookie jar:

```
curl -c cookies.txt -b cookies.txt -X POST https://wireup-agent.onrender.com/api/login \
  -H 'content-type: application/json' \
  -d '{"email":"person@example.com","password":"..."}'
```

Then keep sending the same cookie. Sessions are bound to the account that
created them; admins can see all sessions, regular users only their own.

## 3. Keeping the single service warm

The Blueprint creates a Render Cron Job named `wireup-keepalive`. It runs
`*/14 * * * *`, pings `https://wireup-agent.onrender.com/health`, and keeps the
free web service awake. No external crontab or self-ping machine is required.

`deployment/render/keepalive.crontab` remains as a manual fallback if you ever
deploy without the Blueprint.
