# Hosted WireUp **account authority** — auth and admin approval only.
#
# This image deliberately contains no WireUp backend, no MCP client, no
# arduino-cli, no model credentials, and no project data. Every tool runs on
# the user's own machine; Render only answers "/api/login" and "/api/me".
#
# The previous all-in-one container (backend + agent + arduino-cli) is kept at
# Dockerfile.fullstack for self-hosting, but it is NOT what Render deploys.

FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=4097 \
    AGENT_DATA_DIR=/app/data \
    AGENT_ACCOUNTS_FILE=/app/data/accounts.json \
    AGENT_COOKIE_SAMESITE=none \
    AGENT_COOKIE_SECURE=true \
    AGENT_ALLOWED_ORIGINS=https://wireup-agent.onrender.com

WORKDIR /app

COPY auth-gate-requirements.txt /app/auth-gate-requirements.txt
RUN pip install --no-cache-dir -r /app/auth-gate-requirements.txt

COPY lgraph_agent /app/lgraph_agent
RUN mkdir -p /app/data

EXPOSE 4097

CMD ["sh", "-c", "exec uvicorn lgraph_agent.auth_gate:create_app --factory --host 0.0.0.0 --port ${PORT:-4097} --workers 1"]
