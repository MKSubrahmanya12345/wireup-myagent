# LangGraph agent (OpenCode-style harness)

A standalone LangGraph agent that mirrors OpenCode V2's **tool catalog, agent modes,
session model and workflow**, auto-connects to the running **WireUp MCP** server,
and exposes both its own minimal chat UI and an **OpenAI-compatible API**.
AWS Bedrock (Converse or Mantle) is a first-class provider.

For local development it expects an already-running backend. The packaged Docker
image starts a bundled backend and agent together in one container so hosted
deployments get all `wireup_*` tools without a second service or tunnel.

## Tool surface (86 tools against a live backend)

| Group | Tools |
| --- | --- |
| Files | `read`, `write`, `edit`, `patch`, `glob`, `grep`, `list_directory` |
| Shell | `shell` (foreground/background), `task_output`, `task_cancel` |
| Web | `webfetch`, `websearch` (Exa / Tavily / Brave / DuckDuckGo) |
| Interaction | `todo`, `todo_write`, `question`, `skill`, `subagent`, `task`, `session_rename`, `session_move`, `worktree_list`, `worktree_create`, `worktree_remove` |
| Code Mode | `execute` (restricted Python DSL that calls the catalog and `fetch`; enable with `CODEMODE=true`) |
| WireUp MCP | all 63 advertised tools, auto-prefixed `wireup_*` (status, boards, components, wiring, firmware, compile, simulation, serial, verification, software, BOM, …) |

Native tools write **all code**; `wireup_*` tools only do hardware/simulation/verification.
That boundary is in the system prompt and in the agent-mode tool filters.

## Run

```bash
cd langgraph-agent
python3 -m pip install -r requirements.txt      # or use the repo .venv
./run.sh                                         # http://127.0.0.1:4097
```

The agent auto-discovers `RELAY_URL`/`RELAY_TOKEN` or `OPENAI_API_KEY` from
`langgraph-agent/.env` and the repo `.env`, and connects to
`http://127.0.0.1:$BACKEND_PORT/api/mcp/http` (override with `WIREUP_MCP_URL` /
`WIREUP_MCP_TOKEN`). It reconnects in the background if the MCP session drops.
See `.env.example` for every knob.

## Host just this folder on Render

This folder is self-contained: `backend/` is a runtime copy of the WireUp
backend and `start-all.sh` starts both processes. Push its contents as the repo
root and create a Blueprint from `render.yaml` inside it:

```bash
docker build . -t wireup-all-in-one
docker run --rm -p 4097:4097 \
  -e AWS_ACCESS_KEY_ID=... -e AWS_SECRET_ACCESS_KEY=... \
  -e AGENT_ADMIN_EMAIL=admin@example.com -e AGENT_ADMIN_PASSWORD=... \
  wireup-all-in-one
```

Render publishes only `PORT` (the agent). The backend listens on
`127.0.0.1:8000` inside the same container, and `start-all.sh` gives both
processes the same generated `WIREUP_ACCESS_TOKEN`/`WIREUP_MCP_TOKEN`, so
`/health` should report `mcp.connected: true`.

The Blueprint creates **one** web service with a 1 GB disk mounted at
`/app/data`. That disk stores agent password hashes, backend SQLite data, and
generated secrets. Fill `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
`AGENT_ADMIN_EMAIL`, `AGENT_ADMIN_PASSWORD`, `AGENT_ALLOWED_ORIGINS`, and
`WIREUP_ALLOWED_ORIGINS` in the dashboard. Leave `WIREUP_MCP_URL` and
`WIREUP_MCP_TOKEN` empty — `start-all.sh` sets them.

Pushing `main` to `https://github.com/MKSubrahmanya12345/wireup-agent.git`
triggers Render's automatic deploy. Packaged WireUp launchers connect to the
hosted agent (`https://wireup-agent.onrender.com` by default), open `/login`
when the cookie session is missing, and only let accounts created in `/admin`
use chat or tools. `AGENT_COOKIE_SAMESITE=none` and `AGENT_COOKIE_SECURE=true`
are set by the Blueprint so cross-site launcher cookies work.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/` | Plain chat UI; redirects to `/login` when signed out |
| GET | `/login` | Email/password sign-in page |
| GET | `/admin` | Admin account manager (admin accounts only) |
| GET | `/health` | MCP state, tool count, provider config (public) |
| GET | `/api/info` | OpenCode-like info surface (public) |
| GET | `/api/tools` | Native vs WireUp tool names |
| GET/POST | `/api/session` | List / create sessions |
| GET | `/api/session/{id}` | Session messages |
| POST | `/api/session/{id}/message` | SSE: `token`, `tool_start`, `tool_end`, `done` |
| POST | `/api/chat` | Same stream, creates a session automatically |
| POST | `/api/session/{id}/answer` | Answer a `question` tool prompt |
| POST | `/api/session/{id}/interrupt` | Cancel a running turn |
| GET | `/event` | Global SSE event stream |
| POST | `/api/mcp/reconnect` | Re-discover MCP tools |
| GET | `/v1/models` | OpenAI-compatible model list |
| POST | `/v1/chat/completions` | OpenAI-compatible chat (streaming + non-streaming) |
| GET | `/api/me` | Signed-in account |
| POST | `/api/login`, `/api/logout` | Email/password sign-in and sign-out |
| GET/POST | `/api/admin/users` | List / create accounts |
| PATCH/DELETE | `/api/admin/users/{id}` | Disable/enable or remove an account |
| POST | `/api/admin/users/{id}/password` | Reset an account password |

The admin account comes from `AGENT_ADMIN_EMAIL` / `AGENT_ADMIN_PASSWORD`. Sign
in at `/login`, then open `/admin` to create accounts for everyone else. Every
chat/model endpoint requires an HttpOnly signed-cookie session; there are no
user-facing bearer tokens. `/login`, `/health` and `/api/info` stay public.
Sessions are bound to the account that created them. See
`../RENDER_DEPLOYMENT.md` for the hosted setup and the Blueprint-managed
14-minute `wireup-keepalive` cron job.

Example:

```bash
curl -c cookies.txt -b cookies.txt \
  -X POST http://127.0.0.1:4097/api/login \
  -H 'content-type: application/json' \
  -d '{"email":"admin@example.com","password":"your-password"}'

curl -b cookies.txt -sN http://127.0.0.1:4097/api/chat \
  -H 'content-type: application/json' \
  -d '{"message":"check wireup status and list projects"}'

curl -b cookies.txt -s http://127.0.0.1:4097/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"hello"}]}'
```

OpenAI-compatible clients must first sign in with a cookie jar and keep sending
that cookie (or call through the WireUp frontend, which does it automatically).

## WireUp dock tab

The hardware workspace dock now has an **agent** tab beside Terminal. It keeps one
conversation per WireUp project (`wireup-<projectId>`), streams tokens and tool
activity into the dock, and calls the agent at `VITE_AGENT_BASE_URL`
(default `http://127.0.0.1:4097`). Start `./run.sh` first. The dock sends cookies
with every request and links to the agent's `/login` page on `401`; there is no
token prompt. Cross-origin deployments must list the exact frontend origin in
`AGENT_ALLOWED_ORIGINS` and use `AGENT_COOKIE_SAMESITE=none` when frontend and
agent are on different sites.

## Providers

- `PROVIDER=openai` — any OpenAI-compatible endpoint (`OPENAI_BASE_URL`, `OPENAI_API_KEY`).
- `PROVIDER=bedrock` — `ChatBedrockConverse` with AWS env credentials/region.
- `PROVIDER=bedrock` + `BEDROCK_TRANSPORT=mantle` — Bedrock Mantle's OpenAI-compatible API.
- `PROVIDER=auto` (default) — OpenAI first, Bedrock fallback when both are configured.

Bedrock models are the same catalog WireUp ships in `deployment/agent-box/opencode.jsonc`
(Kimi K2.5, Claude Sonnet 5, Nova Pro/Lite, GPT-5.6 Luna/Terra/Sol).

## Agents and workflow

Primary: `build`, `plan` (read-only). Subagents: `explore` (read-only search),
`general`, `verify` (WireUp verification). The build agent coordinates
`think → code → compile/simulate → read → fix` and serializes WireUp circuit
mutations with a shared `asyncio.Lock`. Revision rules from
`deployment/agent-box/opencode.jsonc` are carried into the system prompt.

Skills are discovered from `.agents/skills`, `.opencode/skills`, `.claude/skills`
and the global OpenCode locations; the model loads them with `skill`.

## Tests

```bash
cd langgraph-agent && ../.venv/bin/python -m pytest -q tests
```

The tests cover the native tool loop, Code Mode restrictions, the graph's
tool-call → answer cycle, and both provider constructors. No backend or API key
is required.
