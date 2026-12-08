import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

import aiosqlite

from app.config import get_settings
from app.core.datetime_utils import ALLOWED_DATETIME_FORMAT_KEYS, ALLOWED_TIMEZONES, set_active_datetime_config

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS app_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    is_encrypted INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS integration_profiles (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    setup_completed INTEGER NOT NULL DEFAULT 0,
    itil_provider TEXT NOT NULL DEFAULT 'generic',
    webhook_api_key_hash TEXT NOT NULL DEFAULT '',
    enabled_vendors TEXT NOT NULL DEFAULT '["lenovo","dell","hp","surface"]',
    bios_mode TEXT NOT NULL DEFAULT 'intune_native',
    prewipe_group_id TEXT NOT NULL DEFAULT '',
    auto_ai_diagnose INTEGER NOT NULL DEFAULT 1,
    dry_run_mode INTEGER NOT NULL DEFAULT 0,
    notify_webhook_url TEXT NOT NULL DEFAULT '',
    notify_on_error INTEGER NOT NULL DEFAULT 1,
    notify_on_success INTEGER NOT NULL DEFAULT 0,
    auto_start_refurbish INTEGER NOT NULL DEFAULT 1,
    auto_start_leasing INTEGER NOT NULL DEFAULT 0,
    cmdb_status_field TEXT NOT NULL DEFAULT 'cmdb_status',
    cmdb_refurbish_statuses TEXT NOT NULL DEFAULT '["Return","Refurbish","Reinstall"]',
    cmdb_leasing_statuses TEXT NOT NULL DEFAULT '["Leasing Return","End of Lease"]',
    dsm_enabled INTEGER NOT NULL DEFAULT 0,
    dsm_base_url TEXT NOT NULL DEFAULT '',
    dsm_auth_type TEXT NOT NULL DEFAULT 'bearer',
    dsm_endpoint_path TEXT NOT NULL DEFAULT '/api/devices/{serial_number}',
    dsm_field_lease_end TEXT NOT NULL DEFAULT 'lease_end_date',
    dsm_field_rental_slip TEXT NOT NULL DEFAULT 'rental_slip_number',
    notify_lang TEXT NOT NULL DEFAULT 'de',
    cmdb_writeback_enabled INTEGER NOT NULL DEFAULT 0,
    cmdb_writeback_preset TEXT NOT NULL DEFAULT 'generic',
    cmdb_writeback_method TEXT NOT NULL DEFAULT 'PATCH',
    cmdb_writeback_url TEXT NOT NULL DEFAULT '',
    cmdb_writeback_auth_type TEXT NOT NULL DEFAULT 'none',
    cmdb_writeback_auth_header TEXT NOT NULL DEFAULT 'X-API-Key',
    cmdb_writeback_status_refurbish TEXT NOT NULL DEFAULT 'Bereit',
    cmdb_writeback_status_leasing TEXT NOT NULL DEFAULT 'Leasing Return',
    cmdb_writeback_quick_statuses TEXT NOT NULL DEFAULT '["Bereit","Leasing Return","Returned","Repair"]',
    cmdb_writeback_payload_template TEXT NOT NULL DEFAULT '{"status":"{{target_status}}","serial_number":"{{serial_number}}"}',
    autopilot_group_tags TEXT NOT NULL DEFAULT '[]',
    retention_days INTEGER NOT NULL DEFAULT 365,
    timezone TEXT NOT NULL DEFAULT 'system',
    datetime_format TEXT NOT NULL DEFAULT '%d.%m.%Y %H:%M:%S',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    role TEXT NOT NULL DEFAULT 'helpdesk',
    preferred_lang TEXT NOT NULL DEFAULT 'de',
    preferred_theme TEXT NOT NULL DEFAULT 'light',
    local_password_hash TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    serial_number TEXT NOT NULL UNIQUE,
    intune_device_id TEXT,
    azure_ad_device_id TEXT,
    entra_object_id TEXT,
    autopilot_identity_id TEXT,
    hardware_hash_sha256 TEXT,
    manufacturer TEXT,
    model TEXT,
    current_state TEXT NOT NULL DEFAULT 'QUEUED',
    in_prewipe_group INTEGER NOT NULL DEFAULT 0,
    workflow_type TEXT NOT NULL DEFAULT 'autopilot_refurbish',
    rental_slip_number TEXT,
    lease_end_date TEXT,
    cleanup_autopilot_done INTEGER NOT NULL DEFAULT 0,
    cleanup_entra_done INTEGER NOT NULL DEFAULT 0,
    cmdb_asset_id TEXT,
    target_group_tag TEXT,
    last_sync_at TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orchestration_jobs (
    id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL UNIQUE,
    ticket_ref TEXT,
    state TEXT NOT NULL,
    state_entered_at TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    is_dry_run INTEGER NOT NULL DEFAULT 0,
    triggered_by TEXT NOT NULL DEFAULT '',
    previous_job_id TEXT,
    workflow_type TEXT NOT NULL DEFAULT 'autopilot_refurbish',
    rental_slip_number TEXT,
    lease_end_date TEXT,
    cmdb_asset_id TEXT,
    target_group_tag TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT REFERENCES orchestration_jobs(id) ON DELETE CASCADE,
    device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    timestamp TEXT NOT NULL,
    source TEXT NOT NULL,
    severity TEXT NOT NULL,
    state_at_event TEXT NOT NULL,
    http_status INTEGER,
    graph_request_id TEXT,
    exit_code INTEGER,
    message TEXT NOT NULL,
    raw_payload TEXT
);

CREATE TABLE IF NOT EXISTS ai_diagnoses (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES orchestration_jobs(id) ON DELETE CASCADE,
    audit_log_id INTEGER REFERENCES audit_logs(id),
    model_used TEXT NOT NULL,
    root_cause TEXT NOT NULL,
    recommended_action TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_state_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES orchestration_jobs(id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    entered_at TEXT NOT NULL,
    exited_at TEXT,
    duration_seconds INTEGER
);

CREATE INDEX IF NOT EXISTS idx_state_history_job ON job_state_history(job_id, id ASC);

CREATE INDEX IF NOT EXISTS idx_audit_job_ts ON audit_logs(job_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_audit_device_ts ON audit_logs(device_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_devices_state ON devices(current_state);
CREATE INDEX IF NOT EXISTS idx_jobs_state ON orchestration_jobs(state);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@asynccontextmanager
async def get_db() -> AsyncIterator[aiosqlite.Connection]:
    settings = get_settings()
    db_path = Path(settings.sqlite_db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(str(db_path), timeout=10.0)
    conn.row_factory = aiosqlite.Row
    try:
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.execute("PRAGMA synchronous = NORMAL;")
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute("PRAGMA busy_timeout = 5000;")
        yield conn
    finally:
        await conn.close()


async def _ensure_column(db: aiosqlite.Connection, table: str, column: str, definition: str) -> None:
    async with db.execute(f"PRAGMA table_info({table})") as cur:
        cols = {row["name"] for row in await cur.fetchall()}
    if column not in cols:
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


async def init_db() -> None:
    async with get_db() as db:
        await db.executescript(SCHEMA_SQL)
        await _ensure_column(db, "integration_profiles", "dry_run_mode", "INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(db, "integration_profiles", "notify_webhook_url", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(db, "integration_profiles", "notify_on_error", "INTEGER NOT NULL DEFAULT 1")
        await _ensure_column(db, "integration_profiles", "notify_on_success", "INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(db, "integration_profiles", "auto_start_refurbish", "INTEGER NOT NULL DEFAULT 1")
        await _ensure_column(db, "integration_profiles", "auto_start_leasing", "INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(db, "integration_profiles", "cmdb_status_field", "TEXT NOT NULL DEFAULT 'cmdb_status'")
        await _ensure_column(db, "integration_profiles", "cmdb_refurbish_statuses", "TEXT NOT NULL DEFAULT '[\"Return\",\"Refurbish\",\"Reinstall\"]'")
        await _ensure_column(db, "integration_profiles", "cmdb_leasing_statuses", "TEXT NOT NULL DEFAULT '[\"Leasing Return\",\"End of Lease\"]'")
        await _ensure_column(db, "integration_profiles", "dsm_enabled", "INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(db, "integration_profiles", "dsm_base_url", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(db, "integration_profiles", "dsm_auth_type", "TEXT NOT NULL DEFAULT 'bearer'")
        await _ensure_column(db, "integration_profiles", "dsm_endpoint_path", "TEXT NOT NULL DEFAULT '/api/devices/{serial_number}'")
        await _ensure_column(db, "integration_profiles", "dsm_field_lease_end", "TEXT NOT NULL DEFAULT 'lease_end_date'")
        await _ensure_column(db, "integration_profiles", "dsm_field_rental_slip", "TEXT NOT NULL DEFAULT 'rental_slip_number'")
        await _ensure_column(db, "integration_profiles", "notify_lang", "TEXT NOT NULL DEFAULT 'de'")
        await _ensure_column(db, "integration_profiles", "cmdb_writeback_enabled", "INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(db, "integration_profiles", "cmdb_writeback_preset", "TEXT NOT NULL DEFAULT 'generic'")
        await _ensure_column(db, "integration_profiles", "cmdb_writeback_method", "TEXT NOT NULL DEFAULT 'PATCH'")
        await _ensure_column(db, "integration_profiles", "cmdb_writeback_url", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(db, "integration_profiles", "cmdb_writeback_auth_type", "TEXT NOT NULL DEFAULT 'none'")
        await _ensure_column(db, "integration_profiles", "cmdb_writeback_auth_header", "TEXT NOT NULL DEFAULT 'X-API-Key'")
        await _ensure_column(db, "integration_profiles", "cmdb_writeback_status_refurbish", "TEXT NOT NULL DEFAULT 'Bereit'")
        await _ensure_column(db, "integration_profiles", "cmdb_writeback_status_leasing", "TEXT NOT NULL DEFAULT 'Leasing Return'")
        await _ensure_column(db, "integration_profiles", "cmdb_writeback_quick_statuses", "TEXT NOT NULL DEFAULT '[\"Bereit\",\"Leasing Return\",\"Returned\",\"Repair\"]'")
        await _ensure_column(db, "integration_profiles", "cmdb_writeback_payload_template", "TEXT NOT NULL DEFAULT '{\"status\":\"{{target_status}}\",\"serial_number\":\"{{serial_number}}\"}'")
        await _ensure_column(db, "integration_profiles", "autopilot_group_tags", "TEXT NOT NULL DEFAULT '[]'")
        await _ensure_column(db, "integration_profiles", "retention_days", "INTEGER NOT NULL DEFAULT 365")
        await _ensure_column(db, "integration_profiles", "timezone", "TEXT NOT NULL DEFAULT 'system'")
        await _ensure_column(db, "integration_profiles", "datetime_format", "TEXT NOT NULL DEFAULT '%d.%m.%Y %H:%M:%S'")
        await _ensure_column(db, "users", "preferred_lang", "TEXT NOT NULL DEFAULT 'de'")
        await _ensure_column(db, "users", "preferred_theme", "TEXT NOT NULL DEFAULT 'light'")
        await _ensure_column(db, "users", "local_password_hash", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(db, "devices", "workflow_type", "TEXT NOT NULL DEFAULT 'autopilot_refurbish'")
        await _ensure_column(db, "devices", "rental_slip_number", "TEXT")
        await _ensure_column(db, "devices", "lease_end_date", "TEXT")
        await _ensure_column(db, "devices", "cleanup_autopilot_done", "INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(db, "devices", "cleanup_entra_done", "INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(db, "devices", "cmdb_asset_id", "TEXT")
        await _ensure_column(db, "devices", "target_group_tag", "TEXT")
        await _ensure_column(db, "devices", "is_demo", "INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(db, "orchestration_jobs", "is_dry_run", "INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(db, "orchestration_jobs", "triggered_by", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(db, "orchestration_jobs", "previous_job_id", "TEXT")
        await _ensure_column(db, "orchestration_jobs", "workflow_type", "TEXT NOT NULL DEFAULT 'autopilot_refurbish'")
        await _ensure_column(db, "orchestration_jobs", "rental_slip_number", "TEXT")
        await _ensure_column(db, "orchestration_jobs", "lease_end_date", "TEXT")
        await _ensure_column(db, "orchestration_jobs", "cmdb_asset_id", "TEXT")
        await _ensure_column(db, "orchestration_jobs", "target_group_tag", "TEXT")
        await _ensure_column(db, "orchestration_jobs", "state_entered_at", "TEXT")
        await _ensure_column(db, "orchestration_jobs", "is_demo", "INTEGER NOT NULL DEFAULT 0")
        await db.execute("UPDATE devices SET is_demo = 1 WHERE id LIKE 'demo-dev-%' AND is_demo = 0")
        await db.execute("UPDATE orchestration_jobs SET is_demo = 1 WHERE id LIKE 'demo-job-%' AND is_demo = 0")
        await db.execute(
            """
            INSERT OR IGNORE INTO integration_profiles (
                id, setup_completed, itil_provider, webhook_api_key_hash,
                enabled_vendors, bios_mode, prewipe_group_id, auto_ai_diagnose,
                dry_run_mode, notify_webhook_url, notify_on_error, notify_on_success, updated_at
            ) VALUES (1, 0, 'generic', '', '["lenovo","dell","hp","surface"]', 'intune_native', '', 1, 0, '', 1, 0, ?)
            """,
            (utc_now_iso(),),
        )
        await db.commit()


async def set_config_value(key: str, value: str, is_encrypted: bool = False) -> None:
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO app_config (key, value, is_encrypted, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                is_encrypted = excluded.is_encrypted,
                updated_at = excluded.updated_at
            """,
            (key, value, 1 if is_encrypted else 0, utc_now_iso()),
        )
        await db.commit()


async def get_config_raw(key: str) -> tuple[str, bool] | None:
    async with get_db() as db:
        async with db.execute(
            "SELECT value, is_encrypted FROM app_config WHERE key = ?",
            (key,),
        ) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            return str(row["value"]), bool(row["is_encrypted"])


async def get_integration_profile() -> dict[str, Any]:
    async with get_db() as db:
        async with db.execute("SELECT * FROM integration_profiles WHERE id = 1") as cursor:
            row = await cursor.fetchone()
            if not row:
                return {
                    "setup_completed": False,
                    "itil_provider": "generic",
                    "webhook_api_key_hash": "",
                    "enabled_vendors": ["lenovo", "dell", "hp", "surface"],
                    "bios_mode": "intune_native",
                    "prewipe_group_id": "",
                    "auto_ai_diagnose": True,
                }
            data = dict(row)
            data["setup_completed"] = bool(data["setup_completed"])
            data["auto_ai_diagnose"] = bool(data["auto_ai_diagnose"])
            data["dry_run_mode"] = bool(data.get("dry_run_mode", 0))
            data["notify_on_error"] = bool(data.get("notify_on_error", 1))
            data["notify_on_success"] = bool(data.get("notify_on_success", 0))
            data["auto_start_refurbish"] = bool(data.get("auto_start_refurbish", 1))
            data["auto_start_leasing"] = bool(data.get("auto_start_leasing", 0))
            data["dsm_enabled"] = bool(data.get("dsm_enabled", 0))
            data["cmdb_writeback_enabled"] = bool(data.get("cmdb_writeback_enabled", 0))
            data["cmdb_writeback_quick_statuses"] = json.loads(data.get("cmdb_writeback_quick_statuses") or '["Bereit","Leasing Return","Returned","Repair"]')
            raw_tags_val = data.get("autopilot_group_tags") or "[]"
            try:
                parsed_tags = json.loads(raw_tags_val) if isinstance(raw_tags_val, str) else list(raw_tags_val)
            except Exception:
                parsed_tags = [x.strip() for x in str(raw_tags_val).split(",")]
            data["autopilot_group_tags"] = [str(x).strip() for x in parsed_tags if str(x).strip()]
            data["enabled_vendors"] = json.loads(data["enabled_vendors"] or "[]")
            data["cmdb_refurbish_statuses"] = json.loads(data.get("cmdb_refurbish_statuses") or "[]")
            data["cmdb_leasing_statuses"] = json.loads(data.get("cmdb_leasing_statuses") or "[]")
            try:
                r_days = int(data.get("retention_days") or 365)
            except (TypeError, ValueError):
                r_days = 365
            data["retention_days"] = max(30, min(3650, r_days))
            tz_val = str(data.get("timezone") or "system")
            data["timezone"] = tz_val if tz_val in ALLOWED_TIMEZONES else "system"
            fmt_val = str(data.get("datetime_format") or "%d.%m.%Y %H:%M:%S")
            data["datetime_format"] = fmt_val if fmt_val in ALLOWED_DATETIME_FORMAT_KEYS else "%d.%m.%Y %H:%M:%S"
            set_active_datetime_config(data["timezone"], data["datetime_format"])
            return data


async def is_setup_completed() -> bool:
    profile = await get_integration_profile()
    return bool(profile["setup_completed"])


async def get_user_preferred_lang(username: str) -> str | None:
    if not username:
        return None
    async with get_db() as db:
        async with db.execute("SELECT preferred_lang FROM users WHERE username = ?", (username,)) as cur:
            row = await cur.fetchone()
            return str(row["preferred_lang"]) if row and row["preferred_lang"] in ("de", "en") else None


async def upsert_user_lang(username: str, role: str, lang: str) -> None:
    if not username or lang not in ("de", "en"):
        return
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO users (username, role, preferred_lang, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(username) DO UPDATE SET
                role = excluded.role,
                preferred_lang = excluded.preferred_lang,
                updated_at = excluded.updated_at
            """,
            (username, role, lang, utc_now_iso()),
        )
        await db.commit()


async def get_user_prefs(username: str) -> dict[str, str]:
    if not username:
        return {"preferred_lang": "de", "preferred_theme": "light"}
    async with get_db() as db:
        async with db.execute(
            "SELECT preferred_lang, preferred_theme FROM users WHERE username = ?",
            (username,),
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return {"preferred_lang": "de", "preferred_theme": "light"}
            lang = str(row["preferred_lang"]) if row["preferred_lang"] in ("de", "en") else "de"
            theme = str(row["preferred_theme"]) if row["preferred_theme"] in ("light", "dark", "system") else "light"
            return {"preferred_lang": lang, "preferred_theme": theme}


async def upsert_user_prefs(
    username: str,
    role: str,
    *,
    lang: str | None = None,
    theme: str | None = None,
    password_hash: str | None = None,
) -> None:
    if not username:
        return
    cur_prefs = await get_user_prefs(username)
    new_lang = lang if lang in ("de", "en") else cur_prefs["preferred_lang"]
    new_theme = theme if theme in ("light", "dark", "system") else cur_prefs["preferred_theme"]
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO users (username, role, preferred_lang, preferred_theme, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(username) DO UPDATE SET
                role = excluded.role,
                preferred_lang = excluded.preferred_lang,
                preferred_theme = excluded.preferred_theme,
                updated_at = excluded.updated_at
            """,
            (username, role, new_lang, new_theme, utc_now_iso()),
        )
        if password_hash:
            await db.execute(
                "UPDATE users SET local_password_hash = ?, updated_at = ? WHERE username = ?",
                (password_hash, utc_now_iso(), username),
            )
        await db.commit()


async def insert_audit_log(
    *,
    device_id: str,
    job_id: str | None,
    source: str,
    severity: str,
    state_at_event: str,
    message: str,
    http_status: int | None = None,
    graph_request_id: str | None = None,
    exit_code: int | None = None,
    raw_payload: str | None = None,
) -> int:
    async with get_db() as db:
        cursor = await db.execute(
            """
            INSERT INTO audit_logs (
                job_id, device_id, timestamp, source, severity, state_at_event,
                http_status, graph_request_id, exit_code, message, raw_payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                device_id,
                utc_now_iso(),
                source,
                severity,
                state_at_event,
                http_status,
                graph_request_id,
                exit_code,
                message,
                raw_payload,
            ),
        )
        await db.commit()
        return int(cursor.lastrowid or 0)


async def record_state_transition(
    db: aiosqlite.Connection,
    job_id: str,
    new_state: str,
    now_iso: str,
    *,
    is_terminal: bool = False,
) -> None:
    """Close any open state history entry for job_id and open a new one."""
    async with db.execute(
        """
        SELECT id, entered_at FROM job_state_history
        WHERE job_id = ? AND exited_at IS NULL
        ORDER BY id DESC LIMIT 1
        """,
        (job_id,),
    ) as cur:
        prev = await cur.fetchone()

    if prev:
        try:
            t_prev = datetime.fromisoformat(str(prev["entered_at"]).replace("Z", "+00:00"))
            t_now = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
            if t_prev.tzinfo is None:
                t_prev = t_prev.replace(tzinfo=timezone.utc)
            if t_now.tzinfo is None:
                t_now = t_now.replace(tzinfo=timezone.utc)
            dur = max(0, int((t_now - t_prev).total_seconds()))
        except Exception:
            dur = 0
        await db.execute(
            "UPDATE job_state_history SET exited_at = ?, duration_seconds = ? WHERE id = ?",
            (now_iso, dur, int(prev["id"])),
        )

    await db.execute(
        """
        INSERT INTO job_state_history (job_id, state, entered_at, exited_at, duration_seconds)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            job_id,
            new_state,
            now_iso,
            now_iso if is_terminal else None,
            0 if is_terminal else None,
        ),
    )
