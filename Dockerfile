# Domain Portfolio CRM - CapRover / VPS production image
# - All keys go through environment variables (never baked into the image).
# - gunicorn -w 1 is MANDATORY: APScheduler must not duplicate its crons.
# - --threads 8: up to 8 concurrent requests, /api/health never blocked.
# - CRM_DATA_DIR=/data (persistent volume): portfolio.db is stored there.
#   On first start, _ensure_schema() creates /data/portfolio.db automatically.
# - Optional: dedicated container for the redirect engine (port 8080):
#     python services/redirect_engine.py   (active by default, REDIRECT_ENGINE_ENABLED=1)
FROM python:3.12-slim

# OCI image labels (provenance + licensing metadata only - no secrets,
# no functional impact). See LICENSE (PolyForm Noncommercial 1.0.0).
LABEL org.opencontainers.image.title="AssetCurators OS" \
      org.opencontainers.image.description="Self-hosted Domain Portfolio CRM, Multi-Marketplace Sync, Sovereign Sales Landers & AI Operations Agent" \
      org.opencontainers.image.authors="Hafid Baslam <hafid@AssetCurators.com>" \
      org.opencontainers.image.vendor="AssetCurators" \
      org.opencontainers.image.url="https://www.linkedin.com/in/hafid-baslam/" \
      org.opencontainers.image.licenses="PolyForm-Noncommercial-1.0.0" \
      org.opencontainers.image.version="1.0.0"

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CRM_DATA_DIR=/data

# curl: HTTP fallback for the Unstoppable API (the edge WAF answers 418 to
# the python-requests TLS fingerprint; curl gets through with HTTP/2). No other use.
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py ./
COPY blueprints/ blueprints/
COPY connectors/ connectors/
COPY services/ services/
COPY static/ static/
COPY templates/ templates/
COPY LICENSE NOTICE ./
# No COPY of portfolio.db: excluded from Git (.gitignore), a clean clone
# would break the build. /data/portfolio.db is generated on first start (volume).
RUN mkdir -p /app/logs /data

# Non-root execution in production
RUN adduser --disabled-password --gecos "" crmuser && chown -R crmuser:crmuser /app /data
USER crmuser

VOLUME ["/data"]
EXPOSE 3000

# Container health check (CapRover / Docker restart policy).
# /api/health is the dedicated lightweight route (200 + JSON); curl is already
# installed above. start-period 120s: first start = schema creation + migrations
# of portfolio.db on the volume.
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT:-3000}/api/health" || exit 1

CMD ["sh", "-c", "gunicorn -w 1 --threads 8 --timeout 300 --keep-alive 65 -b 0.0.0.0:${PORT:-3000} app:app"]
