#!/usr/bin/env bash
set -euo pipefail

DB_PATH="${SQLITE_DB_PATH:-/data/orchestrator.db}"
BACKUP_DIR="${SQLITE_BACKUP_DIR:-/data/backups}"
RETENTION="${SQLITE_BACKUP_RETENTION:-14}"

mkdir -p "$(dirname "$DB_PATH")" "$BACKUP_DIR"

if [ -f "$DB_PATH" ] && [ -s "$DB_PATH" ]; then
    TIMESTAMP="$(date -u +%Y%m%d-%H%M%S)"
    BACKUP_FILE="${BACKUP_DIR}/pre-migrate-${TIMESTAMP}.db"
    echo "[entrypoint] Creating online SQLite backup: ${BACKUP_FILE}"
    sqlite3 "$DB_PATH" ".backup '${BACKUP_FILE}'"

    # Alte Backups rotieren (neueste $RETENTION behalten)
    ls -1t "${BACKUP_DIR}"/pre-migrate-*.db 2>/dev/null | tail -n +"$((RETENTION + 1))" | xargs -r rm -f
fi

echo "[entrypoint] Starting Zero-Touch Autopilot Orchestrator (single-worker uvloop)..."
exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port 8000 \
    --workers 1 \
    --loop uvloop \
    --proxy-headers \
    --forwarded-allow-ips="*"
