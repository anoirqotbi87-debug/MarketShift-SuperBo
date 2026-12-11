# Image de base légère et sécurisée pour Python 3.11 (Linux)
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV API_HOST=0.0.0.0
ENV API_PORT=8000

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Utilisateur applicatif non-root
RUN groupadd --system appuser && useradd --system --gid appuser --create-home appuser

COPY requirements-linux.lock .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements-linux.lock

COPY --chown=appuser:appuser . .
RUN mkdir -p /app/logs /app/data /app/models && chown -R appuser:appuser /app/logs /app/data /app/models

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/healthz || exit 1

CMD ["python", "main.py"]
