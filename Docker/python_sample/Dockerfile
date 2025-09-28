# Small, reliable base
FROM python:3.12-slim

# System settings for reliability
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# Create a non-root user
RUN addgroup --system app && adduser --system --ingroup app app

# Install curl for the Docker HEALTHCHECK (kept minimal)
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# Set workdir and copy files
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app.py .

# Use an unprivileged port
EXPOSE 8000

# Health check hits the Flask health endpoint
HEALTHCHECK --interval=30s --timeout=3s --retries=3 CMD curl -fsS http://127.0.0.1:8000/health || exit 1

# Drop privileges
USER app

# Gunicorn is robust & handles graceful shutdowns (SIGTERM)
# -k gthread gives simple threading; tune workers/threads for your host
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "2", "--graceful-timeout", "20", "app:app"]
