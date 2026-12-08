FROM python:3.12-slim-bookworm AS builder

WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /build/wheels -r requirements.txt

FROM python:3.12-slim-bookworm AS runtime

LABEL org.opencontainers.image.title="DeviceFlow" \
      org.opencontainers.image.authors="mrvectorr" \
      org.opencontainers.image.licenses="AGPL-3.0-only" \
      org.opencontainers.image.source="https://github.com/mrvectorr/DeviceFlow"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/Berlin

RUN apt-get update && apt-get install -y --no-install-recommends \
    sqlite3 \
    curl \
    unzip \
    ca-certificates \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -g 10001 orchestrator && \
    useradd -u 10001 -g orchestrator -m -s /bin/bash orchestrator && \
    mkdir -p /app /data/backups && \
    chown -R orchestrator:orchestrator /app /data

WORKDIR /app

COPY --from=builder /build/wheels /wheels
RUN pip install --no-cache-dir /wheels/* && rm -rf /wheels

COPY --chown=orchestrator:orchestrator app ./app
COPY --chown=orchestrator:orchestrator scripts ./scripts
COPY --chown=orchestrator:orchestrator docker/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh && \
    mkdir -p /app/app/static/vendor/fontawesome && \
    curl -fsSL https://use.fontawesome.com/releases/v6.7.2/fontawesome-free-6.7.2-web.zip -o /tmp/fa.zip && \
    unzip -q /tmp/fa.zip "fontawesome-free-6.7.2-web/css/all.min.css" "fontawesome-free-6.7.2-web/webfonts/*" -d /tmp/fa && \
    mv /tmp/fa/fontawesome-free-6.7.2-web/css /app/app/static/vendor/fontawesome/css && \
    mv /tmp/fa/fontawesome-free-6.7.2-web/webfonts /app/app/static/vendor/fontawesome/webfonts && \
    rm -rf /tmp/fa /tmp/fa.zip && \
    chown -R orchestrator:orchestrator /app/app/static

USER orchestrator

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/healthz || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]
