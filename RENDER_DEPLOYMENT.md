# Render deployment: backend + LangGraph agent

`render.yaml` creates three Render resources from this repo:

| Resource | Purpose | Image / command |
| --- | --- | --- |
| `wireup-backend` | WireUp FastAPI backend + MCP tools | `backend/Dockerfile` |
| `wireup-langgraph-agent` | Hosted LangGraph agent with email/password login | `langgraph-agent/Dockerfile` |
| `wireup-keepalive` | Self-request every 14 minutes | `scripts/keepalive.py` |

## Host only the agent

If you do **not** want to deploy the WireUp backend, use
`langgraph-agent/render.yaml` instead of the root `render.yaml`:

1. Make a repo whose root is the `langgraph-agent/` folder (copy/commit these
   files: `Dockerfile`, `requirements.txt`, `lgraph_agent/`, `render.yaml`,
   `keepalive.py`, `.dockerignore`).
2. In Render, choose **New → Blueprint** and select that `render.yaml`.
3. Fill `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AGENT_ADMIN_EMAIL`,
   `AGENT_ADMIN_PASSWORD`, `AGENT_ALLOWED_ORIGINS`, and `SELF_PING_URL` (for
   example `https://<your-agent>.onrender.com/health`).
   `WIREUP_MCP_URL` / `WIREUP_MCP_TOKEN` can be left empty if there is no WireUp
   backend; the agent still boots and serves `/health`, just without the
   `wireup_*` tools.
4. Deploy. Then use `/admin` exactly as described below.

The same `Dockerfile` also works from the monorepo: build it with the
`langgraph-agent/` folder as the Docker context, e.g.
`docker build langgraph-agent -t wireup-langgraph-agent`.

## 1. Deploy the full Blueprint

1. Push this repo to GitHub/GitLab.
2. In Render, choose **New → Blueprint** and select `render.yaml`.
3. Fill the `sync: false` values:
   - Backend: `DATABASE_URL`, `WIREUP_ACCESS_TOKEN`, `WIREUP_ALLOWED_ORIGINS`
     (the exact frontend origin), `WIREUP_MCP_TOKEN`, optional relay/compiler
     URLs, and AWS keys if the backend also calls Bedrock.
   - Agent: `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `WIREUP_MCP_URL`
     (for example `https://wireup-backend.onrender.com/api/mcp/http`),
     `WIREUP_MCP_TOKEN` (same value as the backend), `AGENT_ADMIN_EMAIL`,
     `AGENT_ADMIN_PASSWORD`, and `AGENT_ALLOWED_ORIGINS`.
   - Keepalive: `SELF_PING_URL`, for example
     `https://wireup-langgraph-agent.onrender.com/health`.
4. Deploy. The agent's password hashes are stored on the mounted disk at
   `/app/data/accounts.json`, so accounts survive redeploys.

The backend image keeps `backend.run` behaviour: Render's `PORT` makes it bind
`0.0.0.0` and disables the reloader. `/api/health` is public when
`WIREUP_DEPLOYMENT=production` and `WIREUP_PUBLIC_HEALTH=true`.

The agent image defaults to **AWS Bedrock** (`PROVIDER=bedrock`,
`AWS_REGION=us-east-1`, `BEDROCK_DEFAULT_MODEL=moonshotai.kimi-k2.5`). It uses
the access keys supplied above; no keys are baked into the image. If WireUp
MCP is temporarily unreachable, the agent still boots and serves `/health`;
it retries the MCP connection every 30 seconds.

## 2. Sign in and add accounts

Both apps use the same email/password model and HttpOnly cookie sessions. No
user-facing token is issued or stored in the browser.

- WireUp studio: open the hosted frontend; unauthenticated users land on
  `/login`. The administrator is bootstrapped on a fresh database by
  `backend/scripts/create_admin.py`; additional accounts are created in the
  backend admin area.
- LangGraph agent: open `/login` at the agent origin and sign in with
  `AGENT_ADMIN_EMAIL` / `AGENT_ADMIN_PASSWORD`. Then open `/admin` to create
  accounts for everyone else, reset passwords, or disable/remove accounts.

Passwords are stored as PBKDF2 hashes (backend uses bcrypt) — never cleartext.
Until an account signs in, all agent chat/model endpoints return `401`.
`/login`, `/health` and `/api/info` stay public for the login page, Render
health checks, and the keepalive.

For the WireUp frontend dock, set only the agent origin:

```
VITE_AGENT_BASE_URL=https://wireup-langgraph-agent.onrender.com
```

The dock opens the agent's login page when it receives `401`. Cookie auth needs
`AGENT_ALLOWED_ORIGINS` to name the exact frontend origin and
`AGENT_COOKIE_SAMESITE=none` when the two services are on different sites. The
backend equivalent is `WIREUP_ALLOWED_ORIGINS` plus `WIREUP_COOKIE_SAMESITE=none`.

For API/OpenAI-compatible clients, sign in first with a cookie jar:

```
curl -c cookies.txt -b cookies.txt -X POST https://<agent>/api/login \
  -H 'content-type: application/json' \
  -d '{"email":"person@example.com","password":"..."}'
```

Then keep sending the same cookie. Sessions are bound to the account that
created them; admins can see all sessions, regular users only their own.

## 3. 14-minute keepalive

The full Blueprint uses `scripts/keepalive.py`; the agent-only Blueprint uses
`langgraph-agent/keepalive.py`. Both run `*/14 * * * *` (UTC) and request every URL in
`SELF_PING_URL` (or comma-separated `SELF_PING_URLS`). It exits successfully on
any HTTP response below 500, because even a 401 proves the web service woke up.
To keep both services warm, set:

```
SELF_PING_URL=https://wireup-langgraph-agent.onrender.com/health,https://wireup-backend.onrender.com/api/health
```

You can also run the same job from any external cron; see
`deployment/render/keepalive.crontab`:

```
*/14 * * * * cd /path/to/wireup-mcp && python3 scripts/keepalive.py
```
