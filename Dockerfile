FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    ORDER_SERVICE_AUTO_MIGRATE=true \
    PORT=10000

WORKDIR /app

# Install Python dependencies first to leverage Docker layer caching.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy only runtime files needed by the service.
COPY src/ src/
COPY migrations/ migrations/
COPY web/ web/

# Create a non-root user and writable data directory (for optional SQLite fallback).
RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 10000

# Binds to 0.0.0.0, reads Render's PORT and DATABASE_URL env vars automatically,
# and applies checksum-verified PostgreSQL migrations on startup before serving.
CMD ["python", "-m", "order_service", "--host", "0.0.0.0"]
