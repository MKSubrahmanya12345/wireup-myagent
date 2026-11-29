# LangGraph agent (OpenCode-style harness)

A standalone LangGraph agent that mirrors OpenCode V2's **tool catalog, agent modes,
session model and workflow**, auto-connects to the running **WireUp MCP** server,
and exposes both its own minimal chat UI and an **OpenAI-compatible API**.
AWS Bedrock (Converse or Mantle) is a first-class provider.

It does **not** start, stop, or modify the WireUp backend.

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

This folder is self-contained. Push its contents as the repo root and create a
Blueprint from `render.yaml` inside it:

```bash
docker build . -t wireup-langgraph-agent   # from langgraph-agent/
docker run --rm -p 4097:4097 \
  -e PROVIDER=bedrock -e AWS_ACCESS_KEY_ID=... -e AWS_SECRET_ACCESS_KEY=... \
  -e AGENT_ADMIN_PASSWORD=... wireup-langgraph-agent
```

On Render the Blueprint creates the agent web service (with a 1 GB disk at
`/app/data` for the allowlist) and a 14-minute keepalive cron using
`keepalive.py`. Fill `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
`AGENT_ADMIN_PASSWORD`, and `SELF_PING_URL` in the dashboard. `WIREUP_MCP_URL`
is optional; without it the agent still boots and serves `/health`, but the
`wireup_*` tools are unavailable. Full steps are in `../RENDER_DEPLOYMENT.md`.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/` | Plain chat UI (message list + input only) |
| GET | `/admin` | Admin login + allowlist manager |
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
| GET/POST | `/api/admin/session`, `/api/admin/login`, `/api/admin/logout` | Admin session |
| GET/POST | `/api/admin/allowlist` | List / approve people |
| PATCH/DELETE | `/api/admin/allowlist/{id}` | Revoke/restore or remove a person |
| POST | `/api/admin/allowlist/{id}/rotate` | Issue a replacement token |

Set `AGENT_ADMIN_PASSWORD` (or `AGENT_ADMIN_TOKEN`) to enable the allowlist.
Every chat/model endpoint then requires `Authorization: Bearer <user-token>`
issued from `/admin`; `/health` and `/api/info` stay public. Sessions are bound
to the person who created them. See `../RENDER_DEPLOYMENT.md` for the hosted
setup and the 14-minute keepalive.

Example:

```bash
curl -sN http://127.0.0.1:4097/api/chat \
  -H 'content-type: application/json' \
  -H 'authorization: Bearer wu_...' \
  -d '{"message":"check wireup status and list projects"}'

curl -s http://127.0.0.1:4097/v1/chat/completions \
  -H 'content-type: application/json' \
  -H 'authorization: Bearer wu_...' \
  -d '{"model":"auto","messages":[{"role":"user","content":"hello"}]}'
```

Point any OpenAI SDK at it:

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:4097/v1", api_key="wu_...")
print(client.chat.completions.create(
    model="auto", messages=[{"role": "user", "content": "hello"}]
).choices[0].message.content)
```

## WireUp dock tab

The hardware workspace dock now has an **agent** tab beside Terminal. It keeps one
conversation per WireUp project (`wireup-<projectId>`), streams tokens and tool
activity into the dock, and calls the agent at `VITE_AGENT_BASE_URL`
(default `http://127.0.0.1:4097`). Start `./run.sh` first; the service allows
cross-origin requests via `AGENT_ALLOWED_ORIGINS` (default `*`). When the agent
allowlist is enabled, set `VITE_AGENT_TOKEN` (or paste the token into the prompt
shown on a 401) so the dock sends `Authorization: Bearer <token>`.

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
