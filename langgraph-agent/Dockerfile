# LangGraph agent image for Render (build from the repository root):
#   docker build -f langgraph-agent/Dockerfile -t wireup-langgraph-agent .
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=4097 \
    PROVIDER=bedrock \
    AWS_REGION=us-east-1 \
    BEDROCK_DEFAULT_MODEL=moonshotai.kimi-k2.5 \
    AGENT_ALLOWLIST_FILE=/app/data/allowlist.json \
    WORKSPACE=/workspace

WORKDIR /app

COPY langgraph-agent/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY langgraph-agent /app
# Render mounts its persistent disk over /app/data; run as root so the mounted
# directory is writable without a separate chown step on every deploy.
RUN mkdir -p /app/data /workspace

EXPOSE 4097

# The allowlist lives on /app/data, which render.yaml mounts as a persistent disk.
CMD ["python", "-m", "lgraph_agent"]
