# WireUp agent box — ONE web service that contains:
#   * the free-model relay (../relay) on the public $PORT
#   * the OpenCode server on 127.0.0.1:4096, proxied by that same port
#
# It carries no WireUp code and no database: the agent reaches WireUp over
# remote MCP and reaches models over the relay. Build from the repository root:
#   docker build -f deployment/agent-box/Dockerfile -t wireup-agent-box .
FROM node:22-slim

ARG OPENCODE_VERSION=2.2.5
ENV NODE_ENV=production \
    OPENCODE_VERSION=${OPENCODE_VERSION} \
    OPENCODE_LOG_LEVEL=WARN \
    PORT=10000 \
    OPENCODE_PORT=4096 \
    PYTHONUNBUFFERED=1 \
    GATEWAY_UPSTREAM=http://127.0.0.1:4096 \
    # OpenCode only registers its native websearch tool for the opencode/go
    # providers or when Exa/Parallel is enabled. The box uses the relay/Bedrock
    # providers, so opt in here; no API key is required.
    OPENCODE_ENABLE_EXA=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-pip ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

COPY deployment/agent-box/install-opencode.sh /usr/local/bin/install-opencode
RUN chmod +x /usr/local/bin/install-opencode && install-opencode

WORKDIR /app
# The relay is a plain Python package; its deps are the only Python we need.
COPY relay/requirements.txt /app/relay/requirements.txt
RUN python3 -m pip install --no-cache-dir --break-system-packages -r /app/relay/requirements.txt

COPY relay /app/relay
COPY deployment/agent-box/opencode.jsonc /app/opencode.json
COPY deployment/agent-box/start.sh /app/start.sh
RUN chmod +x /app/start.sh

EXPOSE 10000
# Render (and most hosts) inject $PORT; the health check hits the relay.
CMD ["/app/start.sh"]
