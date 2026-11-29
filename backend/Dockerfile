# WireUp backend image for Render (build from the repository root):
#   docker build -f backend/Dockerfile -t wireup-backend .
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app

COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt

COPY backend /app/backend
RUN useradd --create-home --uid 10001 wireup \
    && mkdir -p /app/backend/data \
    && chown -R wireup:wireup /app/backend/data

USER wireup
EXPOSE 8000

# backend.run binds 0.0.0.0 when Render injects PORT and never enables reload.
CMD ["python", "-m", "backend.run"]
