# Render deployment: backend + LangGraph agent

`render.yaml` creates three Render resources from this repo:

| Resource | Purpose | Image / command |
| --- | --- | --- |
| `wireup-backend` | WireUp FastAPI backend + MCP tools | `backend/Dockerfile` |
| `wireup-langgraph-agent` | Hosted LangGraph agent with admin allowlist | `langgraph-agent/Dockerfile` |
| `wireup-keepalive` | Self-request every 14 minutes | `scripts/keepalive.py` |

## Host only the agent

If you do **not** want to deploy the WireUp backend, use
`langgraph-agent/render.yaml` instead of the root `render.yaml`:

1. Make a repo whose root is the `langgraph-agent/` folder (copy/commit these
   files: `Dockerfile`, `requirements.txt`, `lgraph_agent/`, `render.yaml`,
   `keepalive.py`, `.dockerignore`).
2. In Render, choose **New → Blueprint** and select that `render.yaml`.
3. Fill `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AGENT_ADMIN_PASSWORD`, and
   `SELF_PING_URL` (for example `https://<your-agent>.onrender.com/health`).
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
   - Backend: `DATABASE_URL`, `WIREUP_ACCESS_TOKEN`, `WIREUP_ALLOWED_ORIGINS`,
     `WIREUP_MCP_TOKEN`, optional relay/compiler URLs, and AWS keys if the backend
     also calls Bedrock.
   - Agent: `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `WIREUP_MCP_URL`
     (for example `https://wireup-backend.onrender.com/api/mcp/http`),
     `WIREUP_MCP_TOKEN` (same value as the backend), and `AGENT_ADMIN_PASSWORD`.
   - Keepalive: `SELF_PING_URL`, for example
     `https://wireup-langgraph-agent.onrender.com/health`.
4. Deploy. The agent's allowlist is stored on the mounted disk at
   `/app/data/allowlist.json`, so it survives redeploys.

The backend image keeps `backend.run` behaviour: Render's `PORT` makes it bind
`0.0.0.0` and disables the reloader. `/api/health` is public when
`WIREUP_DEPLOYMENT=production` and `WIREUP_PUBLIC_HEALTH=true`.

The agent image defaults to **AWS Bedrock** (`PROVIDER=bedrock`,
`AWS_REGION=us-east-1`, `BEDROCK_DEFAULT_MODEL=moonshotai.kimi-k2.5`). It uses
the access keys supplied above; no keys are baked into the image. If WireUp
MCP is temporarily unreachable, the agent still boots and serves `/health`;
it retries the MCP connection every 30 seconds.

## 2. Allow people into the agent

Setting `AGENT_ADMIN_PASSWORD` automatically enables the allowlist. Open:

```
https://wireup-langgraph-agent.onrender.com/admin
```

Sign in with that password, add each person's email/username, and copy the
one-time token shown after creation. Tokens are stored as SHA-256 hashes and
cannot be retrieved later — use **New token** in the admin table to rotate one.
**Revoke** disables a person without deleting their row.

Until someone is on the list, all chat/model endpoints return `401`/`403`.
`/health` and `/admin` stay reachable: the first is for Render health checks and
the keepalive, the second is the login page.

Users enter the token when the standalone agent UI prompts for it, or the
WireUp frontend can be built with:

```
VITE_AGENT_BASE_URL=https://wireup-langgraph-agent.onrender.com
VITE_AGENT_TOKEN=wu_...
```

For API/OpenAI-compatible clients, send `Authorization: Bearer wu_...`.
`AGENT_API_KEY` still works as a legacy shared key, but with the allowlist on it
must be paired with `X-Agent-User: <approved email>`.

Sessions are bound to the token that created them. Admin tokens can inspect all
sessions; regular users only see their own.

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
