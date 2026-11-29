# LangGraph agent image. The build context is this folder, so the same image
# works from the monorepo (`docker build langgraph-agent`) or from a repo that
# contains only langgraph-agent/ (`docker build .`).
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

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY lgraph_agent /app/lgraph_agent
# Render mounts its persistent disk over /app/data; run as root so the mounted
# directory is writable without a separate chown step on every deploy.
RUN mkdir -p /app/data /workspace

EXPOSE 4097

# The allowlist lives on /app/data, which render.yaml mounts as a persistent disk.
CMD ["python", "-m", "lgraph_agent"]
