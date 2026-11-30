# One Render service: WireUp backend (MCP + tools) and the LangGraph agent.
# Build context is this folder, so the image is self-contained on Render.
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=4097 \
    PROVIDER=bedrock \
    AWS_REGION=us-east-1 \
    BEDROCK_DEFAULT_MODEL=moonshotai.kimi-k2.5 \
    WIREUP_DEPLOYMENT=production \
    WIREUP_PUBLIC_HEALTH=true \
    WIREUP_MCP_URL=http://127.0.0.1:8000/api/mcp/http \
    WIREUP_ALLOWED_ORIGINS=https://wireup-agent.onrender.com \
    WIREUP_COOKIE_SAMESITE=none \
    WIREUP_COOKIE_SECURE=true \
    DATABASE_URL=sqlite+aiosqlite:////app/data/wireup.db \
    WIREUP_DATA_DIR=/app/data \
    WIREUP_PROJECTS_DIR=/app/data/wireup-projects \
    AGENT_ACCOUNTS_FILE=/app/data/accounts.json \
    AGENT_ALLOWED_ORIGINS=https://wireup-agent.onrender.com \
    AGENT_COOKIE_SAMESITE=none \
    AGENT_COOKIE_SECURE=true \
    WORKSPACE=/workspace

WORKDIR /app

# Separate virtualenvs keep the agent's LangChain stack from pin-fighting the
# backend's FastAPI/SQLAlchemy stack, while both run in this one container.
COPY requirements.txt /app/requirements.txt
COPY backend/requirements.txt /app/backend/requirements.txt
RUN python -m venv /opt/agent-venv \
    && /opt/agent-venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/agent-venv/bin/pip install --no-cache-dir -r /app/requirements.txt \
    && python -m venv /opt/backend-venv \
    && /opt/backend-venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/backend-venv/bin/pip install --no-cache-dir -r /app/backend/requirements.txt

COPY lgraph_agent /app/lgraph_agent
COPY backend /app/backend
COPY frontend/public/components-metadata.json /app/frontend/public/components-metadata.json
COPY start-all.sh /app/start-all.sh
RUN mkdir -p /app/data /workspace && chmod +x /app/start-all.sh

# Render publishes only this port. The backend stays on loopback inside the
# container, so the agent can use tools without a second public service.
EXPOSE 4097

CMD ["/app/start-all.sh"]
