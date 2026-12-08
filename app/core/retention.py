import logging
from datetime import datetime, timedelta, timezone

from app.database import get_db, get_integration_profile

logger = logging.getLogger(__name__)

TERMINAL_STATES = (
    "AUTOPILOT_READY",
    "LEASING_RETURN_READY",
    "FAILED",
    "CANCELLED",
)


def clamp_retention_days(days: int) -> int:
    return max(30, min(3650, int(days)))


async def cleanup_expired_records(retention_days: int | None = None) -> dict[str, int]:
    """Delete finished jobs, orphaned devices, and audit logs older than retention_days."""
    if retention_days is None:
        profile = await get_integration_profile()
        retention_days = int(profile.get("retention_days", 365) or 365)

    days = clamp_retention_days(retention_days)
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    deleted_jobs = 0
    deleted_devices = 0
    deleted_logs = 0

    placeholders = ",".join("?" for _ in TERMINAL_STATES)

    async with get_db() as db:
        # 1. Identify expired terminal jobs only (never touch active or PENDING_APPROVAL jobs)
        async with db.execute(
            f"""
            SELECT id FROM orchestration_jobs
            WHERE state IN ({placeholders})
              AND COALESCE(completed_at, state_entered_at, created_at) < ?
            """,
            (*TERMINAL_STATES, cutoff_iso),
        ) as cur:
            expired_job_ids = [str(row["id"]) for row in await cur.fetchall()]

        if expired_job_ids:
            # Process in chunks to stay well within SQLite variable limits
            chunk_size = 400
            for i in range(0, len(expired_job_ids), chunk_size):
                chunk = expired_job_ids[i : i + chunk_size]
                ph = ",".join("?" for _ in chunk)

                await db.execute(f"DELETE FROM ai_diagnoses WHERE job_id IN ({ph})", chunk)

                cur_logs = await db.execute(f"DELETE FROM audit_logs WHERE job_id IN ({ph})", chunk)
                deleted_logs += cur_logs.rowcount if cur_logs.rowcount and cur_logs.rowcount > 0 else 0

                cur_jobs = await db.execute(f"DELETE FROM orchestration_jobs WHERE id IN ({ph})", chunk)
                deleted_jobs += cur_jobs.rowcount if cur_jobs.rowcount and cur_jobs.rowcount > 0 else 0

        # 2. Delete general audit_logs older than retention_days
        await db.execute(
            """
            UPDATE ai_diagnoses
            SET audit_log_id = NULL
            WHERE audit_log_id IN (SELECT id FROM audit_logs WHERE timestamp < ?)
            """,
            (cutoff_iso,),
        )
        cur_old_logs = await db.execute("DELETE FROM audit_logs WHERE timestamp < ?", (cutoff_iso,))
        deleted_logs += cur_old_logs.rowcount if cur_old_logs.rowcount and cur_old_logs.rowcount > 0 else 0

        # 3. Delete orphaned devices that have no remaining orchestration_jobs
        cur_devices = await db.execute(
            """
            DELETE FROM devices
            WHERE id NOT IN (SELECT DISTINCT device_id FROM orchestration_jobs)
            """
        )
        deleted_devices = cur_devices.rowcount if cur_devices.rowcount and cur_devices.rowcount > 0 else 0

        await db.execute("PRAGMA optimize;")
        await db.commit()

    logger.info(
        "Data retention cleanup (retention=%sd, cutoff=%s): deleted_jobs=%d, deleted_devices=%d, deleted_logs=%d",
        days,
        cutoff_iso,
        deleted_jobs,
        deleted_devices,
        deleted_logs,
    )
    return {
        "retention_days": days,
        "deleted_jobs": deleted_jobs,
        "deleted_devices": deleted_devices,
        "deleted_logs": deleted_logs,
    }
