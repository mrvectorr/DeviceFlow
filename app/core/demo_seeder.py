import logging
import random
import string
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

from app.database import get_db

logger = logging.getLogger(__name__)

VENDOR_MODELS = [
    ("Lenovo", "ThinkPad T14 Gen 4", "PF4X"),
    ("Lenovo", "ThinkPad X1 Carbon Gen 11", "PF4X"),
    ("Dell", "Latitude 5440", "J9K2"),
    ("Dell", "Latitude 5540", "J9K2"),
    ("HP", "EliteBook 840 G10", "5CG3"),
    ("Microsoft", "Surface Laptop 5", "C02Z"),
]

ACTIVE_STATES = [
    "PENDING_APPROVAL",
    "PRE_FLIGHT",
    "BIOS_RESET_PENDING",
    "WIPING",
    "CLEANUP_CLOUD",
]

TRIGGERED_BY_POOL = [
    "admin",
    "helpdesk.mueller",
    "helpdesk.schmidt",
    "cmdb-webhook",
]

FAILURE_REASONS = [
    ("Graph API 404: Intune managedDevice not found for serial", 404),
    ("Graph API 429: Too Many Requests from Microsoft Graph throttling", 429),
    ("Pre-Flight Check failed: Device lastSyncDateTime older than 60 minutes", None),
    ("BIOS Reset timeout: No mTLS callback received within 4 hours", None),
    ("Wipe timeout: Intune wipe command remained pending after 12 hours", None),
    ("Entra ID cleanup error: Insufficient privileges to remove Autopilot object", 403),
]

RENTAL_SLIPS = [f"MS-2026-{1001 + i}" for i in range(60)]


async def get_demo_count() -> int:
    async with get_db() as db:
        async with db.execute("SELECT COUNT(*) AS cnt FROM devices WHERE is_demo = 1") as cur:
            row = await cur.fetchone()
            return int(row["cnt"]) if row else 0


async def clean_demo_data() -> dict[str, int]:
    """Remove all demo records (is_demo = 1) without touching real devices, users, or settings."""
    async with get_db() as db:
        await db.execute(
            "DELETE FROM ai_diagnoses WHERE job_id IN (SELECT id FROM orchestration_jobs WHERE is_demo = 1)"
        )
        await db.execute(
            "DELETE FROM job_state_history WHERE job_id IN (SELECT id FROM orchestration_jobs WHERE is_demo = 1)"
        )
        cur_logs = await db.execute(
            """
            DELETE FROM audit_logs
            WHERE device_id IN (SELECT id FROM devices WHERE is_demo = 1)
               OR job_id IN (SELECT id FROM orchestration_jobs WHERE is_demo = 1)
            """
        )
        cur_jobs = await db.execute("DELETE FROM orchestration_jobs WHERE is_demo = 1")
        cur_devs = await db.execute("DELETE FROM devices WHERE is_demo = 1")
        await db.execute("PRAGMA optimize;")
        await db.commit()

    deleted_devices = cur_devs.rowcount if cur_devs.rowcount and cur_devs.rowcount > 0 else 0
    deleted_jobs = cur_jobs.rowcount if cur_jobs.rowcount and cur_jobs.rowcount > 0 else 0
    deleted_logs = cur_logs.rowcount if cur_logs.rowcount and cur_logs.rowcount > 0 else 0

    logger.info(
        "Demo data cleaned: deleted_devices=%d, deleted_jobs=%d, deleted_logs=%d",
        deleted_devices,
        deleted_jobs,
        deleted_logs,
    )
    return {
        "deleted_devices": deleted_devices,
        "deleted_jobs": deleted_jobs,
        "deleted_logs": deleted_logs,
    }


def _unique_serial(prefix: str, used: set[str], rng: random.Random) -> str:
    chars = string.ascii_uppercase + string.digits
    while True:
        suffix = "".join(rng.choices(chars, k=6))
        sn = f"{prefix}{suffix}"
        if sn not in used:
            used.add(sn)
            return sn


async def seed_demo_data(count: int = 1000, seed: int | None = None) -> dict:
    """Seed `count` realistic, randomized demo devices (is_demo=1, is_dry_run=1)."""
    await clean_demo_data()

    rng = random.Random(seed)
    now = datetime.now(timezone.utc)

    # Proportional workflow split (~70% refurbish, ~30% leasing)
    refurb_n = int(round(count * 0.70))
    leasing_n = count - refurb_n
    workflows = ["autopilot_refurbish"] * refurb_n + ["leasing_return"] * leasing_n
    rng.shuffle(workflows)

    # Proportional status mix (for 1000: 35 active, 820 success, 95 failed, 50 cancelled)
    active_n = max(1, int(round(count * 0.035))) if count >= 20 else 0
    failed_n = int(round(count * 0.095))
    cancelled_n = int(round(count * 0.050))
    success_n = max(0, count - active_n - failed_n - cancelled_n)

    statuses = (
        [rng.choice(ACTIVE_STATES) for _ in range(active_n)]
        + ["SUCCESS"] * success_n
        + ["FAILED"] * failed_n
        + ["CANCELLED"] * cancelled_n
    )
    rng.shuffle(statuses)

    non_active_n = count - active_n
    b24 = int(round(non_active_n * (80 / 965)))
    b7 = int(round(non_active_n * (180 / 965)))
    b30 = int(round(non_active_n * (320 / 965)))
    bolder = max(0, non_active_n - b24 - b7 - b30)
    non_active_buckets = ["24h"] * b24 + ["7d"] * b7 + ["30d"] * b30 + ["older"] * bolder
    rng.shuffle(non_active_buckets)
    bucket_idx = 0

    async with get_db() as db:
        async with db.execute("SELECT serial_number FROM devices") as cur:
            used_serials = {str(r["serial_number"]) for r in await cur.fetchall()}

        devices_rows = []
        jobs_rows = []
        logs_rows = []
        history_rows = []

        stats_workflow: Counter[str] = Counter()
        stats_state: Counter[str] = Counter()
        stats_bucket: Counter[str] = Counter()

        for idx in range(count):
            wf = workflows[idx]
            raw_status = statuses[idx]
            if raw_status == "SUCCESS":
                state = "AUTOPILOT_READY" if wf == "autopilot_refurbish" else "LEASING_RETURN_READY"
            else:
                state = raw_status

            vendor, model, sn_prefix = rng.choice(VENDOR_MODELS)
            serial = _unique_serial(sn_prefix, used_serials, rng)
            dev_id = f"demo-dev-{uuid.uuid4().hex[:16]}"
            job_id = f"demo-job-{uuid.uuid4().hex[:16]}"
            idem_key = f"demo-idem-{uuid.uuid4().hex}"

            is_active = state in ACTIVE_STATES
            if is_active:
                age_seconds = rng.randint(120, 6 * 3600)
                stats_bucket["active"] += 1
                completed_at = None
            else:
                b = non_active_buckets[bucket_idx]
                bucket_idx += 1
                stats_bucket[b] += 1
                if b == "24h":
                    age_seconds = rng.randint(600, 23 * 3600)
                elif b == "7d":
                    age_seconds = rng.randint(2 * 86400, 7 * 86400 - 60)
                elif b == "30d":
                    age_seconds = rng.randint(8 * 86400, 30 * 86400 - 60)
                else:
                    age_seconds = rng.randint(31 * 86400, 180 * 86400)
                completed_at = (now - timedelta(seconds=age_seconds)).isoformat()

            updated_dt = now - timedelta(seconds=age_seconds)
            total_dur_min = rng.randint(12, 75)
            created_dt = updated_dt - timedelta(minutes=total_dur_min)
            created_at = created_dt.isoformat()
            updated_at = updated_dt.isoformat()

            ticket_ref = None
            if rng.random() < 0.65:
                ticket_ref = (
                    f"INC-2026-{rng.randint(10000, 99999)}"
                    if rng.random() < 0.7
                    else f"SR-{rng.randint(10000, 99999)}"
                )

            rental_slip = None
            lease_end = None
            if wf == "leasing_return":
                rental_slip = rng.choice(RENTAL_SLIPS)
                lease_end = (now + timedelta(days=rng.randint(-60, 180))).strftime("%Y-%m-%d")

            triggered_by = rng.choice(TRIGGERED_BY_POOL)
            retry_count = rng.randint(1, 3) if state == "FAILED" else 0
            cleanup_done = 1 if state in ("AUTOPILOT_READY", "LEASING_RETURN_READY") else 0
            cmdb_asset_id = f"AST-{rng.randint(100000, 999999)}"

            devices_rows.append(
                (
                    dev_id,
                    serial,
                    str(uuid.uuid4()),
                    str(uuid.uuid4()),
                    str(uuid.uuid4()),
                    str(uuid.uuid4()),
                    None,
                    vendor,
                    model,
                    state,
                    1 if state in ("PRE_FLIGHT", "BIOS_RESET_PENDING", "WIPING") else 0,
                    wf,
                    rental_slip,
                    lease_end,
                    cleanup_done,
                    cleanup_done,
                    cmdb_asset_id,
                    None,
                    updated_at,
                    1,
                    updated_at,
                )
            )

            jobs_rows.append(
                (
                    job_id,
                    dev_id,
                    idem_key,
                    ticket_ref,
                    state,
                    updated_at,
                    retry_count,
                    1,  # is_dry_run = 1 ALWAYS
                    triggered_by,
                    None,
                    wf,
                    rental_slip,
                    lease_end,
                    cmdb_asset_id,
                    None,
                    1,  # is_demo = 1 ALWAYS
                    created_at,
                    completed_at,
                )
            )

            # Realistic state history entries
            t_pre = created_dt
            pre_s = rng.randint(5, 25)
            t_bios = t_pre + timedelta(seconds=pre_s)
            if state == "PENDING_APPROVAL":
                history_rows.append((job_id, "PENDING_APPROVAL", updated_at, None, None))
            elif state == "PRE_FLIGHT":
                history_rows.append((job_id, "PRE_FLIGHT", updated_at, None, None))
            elif state == "BIOS_RESET_PENDING":
                history_rows.append((job_id, "PRE_FLIGHT", t_pre.isoformat(), t_bios.isoformat(), pre_s))
                history_rows.append((job_id, "BIOS_RESET_PENDING", updated_at, None, None))
            elif state in ("WIPING", "CLEANUP_CLOUD"):
                bios_s = rng.randint(180, 1200)
                t_wipe = t_bios + timedelta(seconds=bios_s)
                history_rows.append((job_id, "PRE_FLIGHT", t_pre.isoformat(), t_bios.isoformat(), pre_s))
                history_rows.append((job_id, "BIOS_RESET_PENDING", t_bios.isoformat(), t_wipe.isoformat(), bios_s))
                history_rows.append((job_id, state, updated_at, None, None))
            else:
                bios_s = rng.randint(180, 1200)
                wipe_s = rng.randint(600, 2400)
                t_wipe = t_bios + timedelta(seconds=bios_s)
                t_end = t_wipe + timedelta(seconds=wipe_s)
                history_rows.append((job_id, "PRE_FLIGHT", t_pre.isoformat(), t_bios.isoformat(), pre_s))
                history_rows.append((job_id, "BIOS_RESET_PENDING", t_bios.isoformat(), t_wipe.isoformat(), bios_s))
                history_rows.append((job_id, "WIPING", t_wipe.isoformat(), t_end.isoformat(), wipe_s))
                history_rows.append((job_id, state, updated_at, updated_at, 0))

            # 2 to 5 audit_logs
            log_count = rng.randint(2, 5)
            step_messages = [
                ("UI" if triggered_by != "cmdb-webhook" else "WEBHOOK", "INFO", "PRE_FLIGHT", None, f"Job initialized by {triggered_by} (Dry-Run=1, Workflow={wf})."),
                ("GRAPH", "INFO", "PRE_FLIGHT", 200, f"Pre-Flight OK: {vendor} {model} ({serial}) verified in Intune & Entra ID."),
            ]
            if log_count >= 3:
                step_messages.append(("ORCHESTRATOR", "INFO", "WIPING", None, "DRY_RUN_SIMULATED: Remote wipe & BIOS reset simulated without destructive action."))
            if log_count >= 4:
                if state == "FAILED":
                    err_msg, http_code = rng.choice(FAILURE_REASONS)
                    step_messages.append(("GRAPH", "ERROR", "FAILED", http_code, f"{err_msg} (retry {retry_count})."))
                elif state == "CANCELLED":
                    step_messages.append(("UI", "WARNING", "CANCELLED", None, f"Job cancelled by {triggered_by}."))
                elif state in ("AUTOPILOT_READY", "LEASING_RETURN_READY"):
                    step_messages.append(("ORCHESTRATOR", "INFO", state, None, f"DRY_RUN_COMPLETE: Workflow finished cleanly in state {state}."))
                else:
                    step_messages.append(("ORCHESTRATOR", "INFO", state, None, f"Job currently progressing in state {state}."))
            if log_count == 5:
                step_messages.append(("AUDIT", "INFO", state, None, f"Demo audit trail checkpoint recorded for {serial}."))

            for step_idx, (src, sev, st_ev, http_st, msg) in enumerate(step_messages):
                ts = (created_dt + timedelta(minutes=step_idx * 4 + 1)).isoformat()
                logs_rows.append((job_id, dev_id, ts, src, sev, st_ev, http_st, None, None, msg, None))

            stats_workflow[wf] += 1
            stats_state[state] += 1

        await db.executemany(
            """
            INSERT INTO devices (
                id, serial_number, intune_device_id, azure_ad_device_id, entra_object_id,
                autopilot_identity_id, hardware_hash_sha256, manufacturer, model,
                current_state, in_prewipe_group, workflow_type, rental_slip_number,
                lease_end_date, cleanup_autopilot_done, cleanup_entra_done,
                cmdb_asset_id, target_group_tag, last_sync_at, is_demo, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            devices_rows,
        )
        await db.executemany(
            """
            INSERT INTO orchestration_jobs (
                id, device_id, idempotency_key, ticket_ref, state, state_entered_at,
                retry_count, is_dry_run, triggered_by, previous_job_id, workflow_type,
                rental_slip_number, lease_end_date, cmdb_asset_id, target_group_tag,
                is_demo, created_at, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            jobs_rows,
        )
        await db.executemany(
            """
            INSERT INTO job_state_history (
                job_id, state, entered_at, exited_at, duration_seconds
            ) VALUES (?, ?, ?, ?, ?)
            """,
            history_rows,
        )
        await db.executemany(
            """
            INSERT INTO audit_logs (
                job_id, device_id, timestamp, source, severity, state_at_event,
                http_status, graph_request_id, exit_code, message, raw_payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            logs_rows,
        )
        await db.execute("PRAGMA optimize;")
        await db.commit()

    logger.info("Seeded %d demo devices, %d jobs, %d audit_logs", len(devices_rows), len(jobs_rows), len(logs_rows))
    return {
        "devices": len(devices_rows),
        "jobs": len(jobs_rows),
        "audit_logs": len(logs_rows),
        "workflows": dict(stats_workflow),
        "states": dict(stats_state),
        "buckets": dict(stats_bucket),
    }
