# WireUp Software Box — Dedicated Computer-Interface Container for OpenCode
#
# Provides an isolated Linux execution environment (Python 3.12 + FastAPI/Flask +
# Node.js + npm + SQLite + pytest) where OpenCode runs commands (`POST /apps/{id}/exec`),
# supervises user web/API servers (`server.py`, `app.py`, `server.js`, custom cmd),
# and serves live reverse-proxied HTTP traffic for WireUp Studio & `/apps/:slug`.
#
# Build from the repository root (Render Docker Build Context = `.`):
#   docker build -f deployment/software-box/Dockerfile -t wireup-software-box .
FROM python:3.12-slim

ENV PORT=10000 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    SOFTWARE_BOX_WORKSPACE_ROOT=/tmp/wireup-software-box \
    SOFTWARE_BOX_REQUIRE_AUTH=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl sqlite3 nodejs npm \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 10001 wireup

WORKDIR /app

COPY deployment/software-box/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY backend/__init__.py /app/backend/__init__.py
COPY backend/wireup/__init__.py /app/backend/wireup/__init__.py
COPY backend/wireup/core/__init__.py /app/backend/wireup/core/__init__.py
COPY backend/wireup/core/logging_config.py /app/backend/wireup/core/logging_config.py
COPY backend/wireup/core/upstream_errors.py /app/backend/wireup/core/upstream_errors.py
COPY backend/wireup/software/software_box.py /app/backend/wireup/software/software_box.py
COPY deployment/software-box/server.py /app/server.py

RUN mkdir -p /tmp/wireup-software-box && chown -R wireup:wireup /app /tmp/wireup-software-box
USER wireup

EXPOSE 10000
CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-10000}"]
