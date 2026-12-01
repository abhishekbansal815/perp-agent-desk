FROM python:3.12-slim

WORKDIR /app/backend
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

COPY backend/pyproject.toml ./
COPY backend/desk ./desk
RUN pip install --no-cache-dir -e ".[dev]"
COPY backend/ ./
COPY config /app/config

ENV DESK_CONFIG_DIR=/app/config PYTHONUNBUFFERED=1
EXPOSE 8000
HEALTHCHECK CMD curl -fs http://localhost:8000/api/health || exit 1
CMD ["uvicorn", "desk.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
