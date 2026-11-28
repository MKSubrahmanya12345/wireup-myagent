# Agent box (one web service)

Contains everything the third instance runs: the **free-model relay** on the
public port and the **OpenCode server** on loopback behind it. One web service,
one URL, no blueprint. Full design: [`docs/AGENT_BOX.md`](../../docs/AGENT_BOX.md).

| File | Purpose |
| --- | --- |
| `Dockerfile` | `node:22-slim` + python3 + OpenCode 2.2.5 + this repo's `relay/` |
| `start.sh` | starts OpenCode on `127.0.0.1:4096`, waits (max 60 s) for it to accept connections, then runs the relay on `$PORT` |
| `install-opencode.sh` | downloads the pinned Linux release and verifies its published SHA-256 before installation |
| `opencode.jsonc` | default model `wireup-relay/auto`, optional `wireup-bedrock` providers, MCP = WireUp over HTTPS, native OpenCode tools unrestricted |

## Create the service (Render)

**New → Web Service** → this repository → *Runtime* **Docker**, *Dockerfile path*
`deployment/agent-box/Dockerfile`, *Docker build context* `.`, *Health check
path* `/health`.

Environment:

| Variable | Value |
| --- | --- |
| `OPENCODE_API_KEY` | free key from <https://opencode.ai/zen> (the only model key needed for the free relay) |
| `OPENCODE_SERVER_PASSWORD` | long random string |
| `RELAY_TOKEN` | long random string |
| `WIREUP_MCP_URL` | `https://<backend>/api/mcp/http` |
| `WIREUP_MCP_TOKEN` | same as the backend's `WIREUP_MCP_TOKEN` |
| `AWS_REGION` *(optional)* | enables AWS Bedrock chat routed through this box |
| `AWS_BEARER_TOKEN_BEDROCK` or `AWS_ACCESS_KEY_ID` + `AWS_SECRET_ACCESS_KEY` (+ `AWS_SESSION_TOKEN`) *(optional)* | Bedrock auth — same IAM as the backend (`bedrock:InvokeModel*` + `bedrock-mantle:CreateInference`); see [`docs/BEDROCK_PROVIDER.md`](../../docs/BEDROCK_PROVIDER.md) |

Then on the **backend**: `OPENCODE_BASE_URL` = the new service origin,
`OPENCODE_SERVER_PASSWORD` and `RELAY_TOKEN` = the same values. Leave `RELAY_URL`
empty: the relay lives on that origin.

Optional: `RELAY_MODELS` (pin/limit the rotation), `RELAY_DISABLE_MODELS`,
`GATEWAY_READY_TIMEOUT`, `RELAY_POLICY_FASTFAIL_SECONDS` (default `60`; set `0`
to disable). The Docker build pins OpenCode 2.2.5; to change it,
pass `--build-arg OPENCODE_VERSION=<release>` when building the image.

`RELAY_POLICY_FASTFAIL_SECONDS` matters when the box runs `RELAY_MODE=relay`
with OpenCode's own free models. The free allowance is account-level and only
works inside the OpenCode client, so the first `FreeUsageLimitError` proves
every retry will fail too. OpenCode retries a `429` a few times, and each used
to pay another upstream request that could sit for the whole 35 s
`RELAY_FIRST_BYTE_TIMEOUT`. The relay now remembers that decision for 60 s and
answers those retries locally (`x-wireup-relay-fastfail: 1`, visible as
`policy_fastfail` on `/health`); `POST /state/reset` clears it immediately.
The real fix is still `RELAY_MODE=direct` or a catalog with a real key — see
[`docs/AGENT_BOX.md`](../../docs/AGENT_BOX.md#free-tier-reality-check).

OpenCode 2.2.5 is required for tenant-bound WireUp tools: its MCP client sends
the active OpenCode session ID in `ai.opencode/sessionID` metadata. OpenCode
1.19.5 did not send that metadata, so WireUp could not map the shared MCP
credential back to the authenticated WireUp conversation and reported
`tenantBound: false`.

The box does not restrict OpenCode's tools (see `opencode.jsonc`), so the backend
bridge watches for loops instead: `AGENT_REPEAT_FAILURE_LIMIT` (default and hard
maximum `15`) sets how many times one tool may fail with the same message in a
single turn before the turn is aborted and the user is told what kept failing.

**A missing variable does not crash the service.** `start.sh` warns, boots anyway
and `/health` reports what is unconfigured, so a free instance does not
crash-loop while you fix the Environment tab.

## Run locally

```sh
docker build -f deployment/agent-box/Dockerfile -t wireup-agent-box .
docker run -p 10000:10000 \
  -e OPENCODE_API_KEY=… -e OPENCODE_SERVER_PASSWORD=choose-one \
  -e RELAY_TOKEN=local-token \
  -e WIREUP_MCP_URL=http://host.docker.internal:8000/api/mcp/http \
  -e WIREUP_MCP_TOKEN=… \
  wireup-agent-box
```

## Verify

```sh
curl https://<box>/health
# {"ok":true,"configured":9,"available":9,"serving":null,"gateway":"http://127.0.0.1:4096"}

curl -u opencode:$OPENCODE_SERVER_PASSWORD https://<box>/api/info
# OpenCode 2.x server info, including its version

curl -u opencode:$OPENCODE_SERVER_PASSWORD https://<box>/mcp
# {"wireup":{"status":"connected"}}

curl -H "authorization: Bearer $RELAY_TOKEN" https://<box>/state | jq '{serving,available,locked}'
```

If `/api/config` shows an old provider or model, the config file is not the one in the process
working directory — a project config beats `~/.config/opencode/opencode.jsonc`.

## Admin terminal and MCP debugging

The Admin dashboard opens a PTY in this same container. The backend creates an
OpenCode session, saves its signed-in admin owner in Postgres, then launches the
TUI against the *existing* loopback OpenCode server with `--server ... -s <id>`.
Only this pre-created session is tenant-bound: running bare `opencode` opens a
new, unbound session that cannot access account projects in production. After
exiting the TUI, reopen the bound session using the command displayed in the
terminal. The database must be available before a terminal can start.

**Check WireUp MCP** reports both OpenCode's MCP connection state and a real
`tools/list` request made *from this box* to `WIREUP_MCP_URL` with its configured
`WIREUP_MCP_TOKEN`. A connected model provider is not an MCP connection. WireUp
exposes tools (`wireup_status`, `wireup_select_project`, `wireup_add_component`,
etc.), not resources; an empty `resources/list` is expected. If the remote
probe fails, confirm the box's URL/token match the backend's MCP configuration
and that the backend is awake. Never print tokens or AWS keys in the terminal.
