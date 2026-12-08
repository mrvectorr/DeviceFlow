import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone

from app.config import get_settings
from app.core.graph_client import GraphCallMeta, graph_client
from app.database import get_db, get_integration_profile, insert_audit_log, record_state_transition, utc_now_iso

logger = logging.getLogger(__name__)


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        cleaned = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class StateMachine:
    def __init__(self) -> None:
        self._active_jobs: set[str] = set()
        self.last_reconcile_at: str | None = None
        self.last_reconcile_ok: bool = True

    async def _is_cancelled(self, job_id: str) -> bool:
        async with get_db() as db:
            async with db.execute("SELECT state FROM orchestration_jobs WHERE id = ?", (job_id,)) as cur:
                row = await cur.fetchone()
        return bool(row and row["state"] == "CANCELLED")

    async def _set_state(self, job_id: str, device_id: str, new_state: str, *, completed: bool = False) -> None:
        now = utc_now_iso()
        async with get_db() as db:
            if completed:
                cur = await db.execute(
                    """
                    UPDATE orchestration_jobs
                    SET state = ?, state_entered_at = ?, completed_at = ?
                    WHERE id = ? AND state != 'CANCELLED'
                    """,
                    (new_state, now, now, job_id),
                )
            else:
                cur = await db.execute(
                    """
                    UPDATE orchestration_jobs
                    SET state = ?, state_entered_at = ?
                    WHERE id = ? AND state != 'CANCELLED'
                    """,
                    (new_state, now, job_id),
                )
            if cur.rowcount == 1:
                await db.execute(
                    "UPDATE devices SET current_state = ?, updated_at = ? WHERE id = ?",
                    (new_state, now, device_id),
                )
                await record_state_transition(
                    db,
                    job_id,
                    new_state,
                    now,
                    is_terminal=completed or (new_state == "FAILED"),
                )
            await db.commit()

    async def _cleanup_prewipe_group(self, device_id: str, job_id: str, current_state: str) -> None:
        async with get_db() as db:
            async with db.execute(
                "SELECT entra_object_id, in_prewipe_group FROM devices WHERE id = ?",
                (device_id,),
            ) as cur:
                dev = await cur.fetchone()
        if not dev or not dev["in_prewipe_group"] or not dev["entra_object_id"]:
            return

        profile = await get_integration_profile()
        group_id = profile.get("prewipe_group_id", "").strip()
        if not group_id:
            return

        meta = await graph_client.remove_device_from_group(group_id, str(dev["entra_object_id"]))
        if meta.ok:
            async with get_db() as db:
                await db.execute(
                    "UPDATE devices SET in_prewipe_group = 0, updated_at = ? WHERE id = ?",
                    (utc_now_iso(), device_id),
                )
                await db.commit()
            await insert_audit_log(
                device_id=device_id,
                job_id=job_id,
                source="GRAPH_API",
                severity="INFO",
                state_at_event=current_state,
                http_status=meta.http_status,
                graph_request_id=meta.request_id,
                message="Gerät sauber aus SG-Autopilot-PreWipe-Pending entfernt.",
                raw_payload=meta.raw_payload,
            )
        else:
            await insert_audit_log(
                device_id=device_id,
                job_id=job_id,
                source="GRAPH_API",
                severity="WARN",
                state_at_event=current_state,
                http_status=meta.http_status,
                graph_request_id=meta.request_id,
                message="Konnte Gerät nicht aus PreWipe-Gruppe entfernen.",
                raw_payload=meta.raw_payload,
            )

    async def fail_job(
        self,
        job_id: str,
        device_id: str,
        source: str,
        message: str,
        *,
        meta: GraphCallMeta | None = None,
        exit_code: int | None = None,
        raw_payload: str | None = None,
    ) -> None:
        if await self._is_cancelled(job_id):
            return
        await self._cleanup_prewipe_group(device_id, job_id, "FAILED")
        await self._set_state(job_id, device_id, "FAILED", completed=False)
        log_id = await insert_audit_log(
            device_id=device_id,
            job_id=job_id,
            source=source,
            severity="ERROR",
            state_at_event="FAILED",
            http_status=meta.http_status if meta else None,
            graph_request_id=meta.request_id if meta else None,
            exit_code=exit_code,
            message=message,
            raw_payload=raw_payload or (meta.raw_payload if meta else None),
        )

        profile = await get_integration_profile()
        if profile.get("auto_ai_diagnose"):
            try:
                from app.core.ai_analyzer import ai_analyzer

                await ai_analyzer.diagnose_job(job_id, audit_log_id=log_id)
            except Exception as exc:
                logger.warning("Auto-KI-Diagnose fehlgeschlagen für Job %s: %s", job_id, exc)

        if profile.get("notify_on_error", True):
            try:
                from app.core.notifications import send_notification

                async with get_db() as db:
                    async with db.execute(
                        """
                        SELECT d.serial_number, j.ticket_ref
                        FROM orchestration_jobs j
                        JOIN devices d ON d.id = j.device_id
                        WHERE j.id = ?
                        """,
                        (job_id,),
                    ) as cur:
                        info = await cur.fetchone()
                if info:
                    await send_notification(
                        event_type="ERROR",
                        serial=str(info["serial_number"]),
                        device_id=device_id,
                        message=message,
                        ticket_ref=str(info["ticket_ref"] or ""),
                    )
            except Exception as exc:
                logger.warning("Fehler-Benachrichtigung fehlgeschlagen für Job %s: %s", job_id, exc)

    async def approve_job(self, device_id: str, triggered_by: str) -> tuple[bool, str]:
        now = utc_now_iso()
        async with get_db() as db:
            async with db.execute(
                """
                SELECT id FROM orchestration_jobs
                WHERE device_id = ? AND state = 'PENDING_APPROVAL'
                ORDER BY created_at DESC LIMIT 1
                """,
                (device_id,),
            ) as cur:
                row = await cur.fetchone()
            if not row:
                return False, "Kein Job im Zustand PENDING_APPROVAL gefunden."

            job_id = str(row["id"])
            cur = await db.execute(
                """
                UPDATE orchestration_jobs
                SET state = 'QUEUED', state_entered_at = ?, triggered_by = ?
                WHERE id = ? AND state = 'PENDING_APPROVAL'
                """,
                (now, triggered_by, job_id),
            )
            if cur.rowcount == 1:
                await db.execute(
                    "UPDATE devices SET current_state = 'QUEUED', updated_at = ? WHERE id = ?",
                    (now, device_id),
                )
                await record_state_transition(db, job_id, "QUEUED", now, is_terminal=False)
            await db.commit()
            if cur.rowcount != 1:
                return False, "Job konnte nicht freigegeben werden."

        await insert_audit_log(
            device_id=device_id,
            job_id=job_id,
            source="ORCHESTRATOR",
            severity="INFO",
            state_at_event="QUEUED",
            message=f"Warteschlangen-Job freigegeben und gestartet durch {triggered_by}.",
        )
        asyncio.create_task(self.start_job(job_id))
        return True, "Job freigegeben."

    async def approve_bulk(self, triggered_by: str) -> int:
        async with get_db() as db:
            async with db.execute(
                "SELECT DISTINCT device_id FROM orchestration_jobs WHERE state = 'PENDING_APPROVAL'"
            ) as cur:
                rows = await cur.fetchall()
        count = 0
        for r in rows:
            ok, _ = await self.approve_job(str(r["device_id"]), triggered_by)
            if ok:
                count += 1
        return count

    async def cancel_job(self, device_id: str, triggered_by: str) -> tuple[bool, str]:
        now = utc_now_iso()
        async with get_db() as db:
            async with db.execute(
                """
                SELECT id FROM orchestration_jobs
                WHERE device_id = ? AND state IN ('PENDING_APPROVAL', 'QUEUED', 'PREFLIGHT_RUNNING', 'BIOS_RESET_PENDING')
                ORDER BY created_at DESC LIMIT 1
                """,
                (device_id,),
            ) as cur:
                row = await cur.fetchone()
            if not row:
                return False, "Kein aktiver, abbrechbarer Job gefunden."

            job_id = str(row["id"])
            cur = await db.execute(
                """
                UPDATE orchestration_jobs
                SET state = 'CANCELLED', state_entered_at = ?, completed_at = ?
                WHERE id = ? AND state IN ('PENDING_APPROVAL', 'QUEUED', 'PREFLIGHT_RUNNING', 'BIOS_RESET_PENDING')
                """,
                (now, now, job_id),
            )
            if cur.rowcount == 1:
                await db.execute(
                    "UPDATE devices SET current_state = 'CANCELLED', updated_at = ? WHERE id = ?",
                    (now, device_id),
                )
                await record_state_transition(db, job_id, "CANCELLED", now, is_terminal=True)
            await db.commit()
            if cur.rowcount != 1:
                return False, "Job konnte nicht mehr abgebrochen werden."

        await self._cleanup_prewipe_group(device_id, job_id, "CANCELLED")
        await insert_audit_log(
            device_id=device_id,
            job_id=job_id,
            source="ORCHESTRATOR",
            severity="WARN",
            state_at_event="CANCELLED",
            message=f"Job manuell abgebrochen durch {triggered_by}.",
        )
        return True, "Job abgebrochen."

    async def start_job(self, job_id: str) -> None:
        if job_id in self._active_jobs:
            return
        self._active_jobs.add(job_id)
        try:
            async with get_db() as db:
                async with db.execute(
                    """
                    SELECT j.id, j.device_id, j.state, j.is_dry_run, j.workflow_type,
                           j.target_group_tag, d.serial_number
                    FROM orchestration_jobs j
                    JOIN devices d ON d.id = j.device_id
                    WHERE j.id = ?
                    """,
                    (job_id,),
                ) as cur:
                    row = await cur.fetchone()
            if not row or row["state"] not in ("QUEUED", "PREFLIGHT_RUNNING"):
                return

            device_id = str(row["device_id"])
            serial = str(row["serial_number"])
            job_is_dry_run = bool(row["is_dry_run"])
            workflow_type = str(row["workflow_type"] or "autopilot_refurbish")
            target_group_tag = str(row["target_group_tag"] or "").strip()
            await self._set_state(job_id, device_id, "PREFLIGHT_RUNNING")
            profile = await get_integration_profile()

            # 1. Intune Managed Device abrufen
            managed, meta = await graph_client.get_managed_device_by_serial(serial)
            if not meta.ok or not managed:
                await self.fail_job(
                    job_id,
                    device_id,
                    "GRAPH_API",
                    f"Pre-Flight fehlgeschlagen: Gerät '{serial}' nicht in Intune gefunden.",
                    meta=meta,
                )
                return

            intune_id = str(managed["id"])
            azure_ad_device_id = str(managed.get("azureADDeviceId") or "")
            manufacturer = str(managed.get("manufacturer") or "")
            model = str(managed.get("model") or "")
            last_sync = str(managed.get("lastSyncDateTime") or "")

            # Sync-Alter prüfen
            sync_dt = _parse_iso(last_sync)
            max_age_min = get_settings().preflight_max_sync_age_minutes
            if sync_dt:
                age_min = (datetime.now(timezone.utc) - sync_dt).total_seconds() / 60.0
                if age_min > max_age_min:
                    await insert_audit_log(
                        device_id=device_id,
                        job_id=job_id,
                        source="ORCHESTRATOR",
                        severity="WARN",
                        state_at_event="PREFLIGHT_RUNNING",
                        message=f"Letzter Intune-Sync vor {int(age_min)} Min. (> {max_age_min} Min.). Sync wird angestoßen.",
                    )

            # 2. Autopilot Identity prüfen
            autopilot, ap_meta = await graph_client.get_autopilot_identity_by_serial(serial)
            if not ap_meta.ok or not autopilot:
                await self.fail_job(
                    job_id,
                    device_id,
                    "GRAPH_API",
                    f"Pre-Flight fehlgeschlagen: Keine Windows Autopilot Identität für '{serial}' gefunden.",
                    meta=ap_meta,
                )
                return

            ap_id = str(autopilot["id"])
            hw_identifier = str(autopilot.get("hardwareIdentifier") or "")
            hw_hash_sha256 = hashlib.sha256(hw_identifier.encode("utf-8")).hexdigest() if hw_identifier else ""

            # 3. Entra Object ID zwingend über azureADDeviceId auflösen
            if not azure_ad_device_id:
                await self.fail_job(
                    job_id,
                    device_id,
                    "ORCHESTRATOR",
                    "Pre-Flight fehlgeschlagen: azureADDeviceId fehlt am Intune-Gerät.",
                )
                return

            entra_object_id, entra_meta = await graph_client.resolve_entra_object_id(azure_ad_device_id)
            if not entra_meta.ok or not entra_object_id:
                await self.fail_job(
                    job_id,
                    device_id,
                    "GRAPH_API",
                    f"Pre-Flight fehlgeschlagen: Entra Object ID für deviceId '{azure_ad_device_id}' nicht auflösbar.",
                    meta=entra_meta,
                )
                return

            async with get_db() as db:
                await db.execute(
                    """
                    UPDATE devices SET
                        intune_device_id = ?, azure_ad_device_id = ?, entra_object_id = ?,
                        autopilot_identity_id = ?, hardware_hash_sha256 = ?,
                        manufacturer = ?, model = ?, last_sync_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        intune_id,
                        azure_ad_device_id,
                        entra_object_id,
                        ap_id,
                        hw_hash_sha256,
                        manufacturer,
                        model,
                        last_sync,
                        utc_now_iso(),
                        device_id,
                    ),
                )
                await db.commit()

            await insert_audit_log(
                device_id=device_id,
                job_id=job_id,
                source="ORCHESTRATOR",
                severity="INFO",
                state_at_event="PREFLIGHT_RUNNING",
                http_status=200,
                graph_request_id=entra_meta.request_id,
                message=f"Pre-Flight OK ({manufacturer} {model}). Entra Object ID: {entra_object_id}",
            )

            # 4. Dry-Run-Prüfung (global oder pro Job)
            if job_is_dry_run or profile.get("dry_run_mode", False):
                gt_note = f" Group-Tag '{target_group_tag}' würde gesetzt werden." if (workflow_type == "autopilot_refurbish" and target_group_tag) else ""
                sim_details = (
                    "Gruppen-Aufnahme, syncDevice, POST /wipe, Autopilot-Delete und Entra-Delete wurden übersprungen."
                    if workflow_type == "leasing_return"
                    else f"Gruppen-Aufnahme, syncDevice und POST /wipe wurden übersprungen.{gt_note}"
                )
                await insert_audit_log(
                    device_id=device_id,
                    job_id=job_id,
                    source="DRY_RUN_SIMULATED",
                    severity="WARN",
                    state_at_event="DRY_RUN_COMPLETE",
                    http_status=200,
                    message=f"DRY-RUN SIMULIERT ({workflow_type}): Pre-Flight-Check für {serial} erfolgreich. {sim_details}",
                )
                await self._set_state(job_id, device_id, "DRY_RUN_COMPLETE", completed=True)
                return

            # 4b. Autopilot Group Tag setzen (falls Refurbish + target_group_tag angegeben)
            if workflow_type == "autopilot_refurbish" and target_group_tag:
                gt_meta = await graph_client.update_autopilot_group_tag(ap_id, target_group_tag)
                if not gt_meta.ok:
                    await self.fail_job(
                        job_id,
                        device_id,
                        "GRAPH_API",
                        f"Autopilot Group Tag '{target_group_tag}' konnte nicht gesetzt werden.",
                        meta=gt_meta,
                    )
                    return
                await insert_audit_log(
                    device_id=device_id,
                    job_id=job_id,
                    source="GRAPH_API",
                    severity="INFO",
                    state_at_event="PREFLIGHT_RUNNING",
                    http_status=gt_meta.http_status,
                    graph_request_id=gt_meta.request_id,
                    message=f"Autopilot Group Tag '{target_group_tag}' erfolgreich gesetzt (Hybrid -> Cloud-Native vorbereitet).",
                    raw_payload=gt_meta.raw_payload,
                )

            # 5. Gerät in SG-Autopilot-PreWipe-Pending aufnehmen & Sync triggern
            group_id = profile.get("prewipe_group_id", "").strip()
            if not group_id:
                await self.fail_job(
                    job_id,
                    device_id,
                    "ORCHESTRATOR",
                    "PreWipe-Gruppen-ID (SG-Autopilot-PreWipe-Pending) ist nicht konfiguriert.",
                )
                return

            grp_meta = await graph_client.add_device_to_group(group_id, entra_object_id)
            if not grp_meta.ok:
                await self.fail_job(
                    job_id,
                    device_id,
                    "GRAPH_API",
                    "Hinzufügen zur PreWipe-Gruppe fehlgeschlagen.",
                    meta=grp_meta,
                )
                return

            async with get_db() as db:
                await db.execute(
                    "UPDATE devices SET in_prewipe_group = 1, updated_at = ? WHERE id = ?",
                    (utc_now_iso(), device_id),
                )
                await db.commit()

            sync_meta = await graph_client.sync_managed_device(intune_id)
            await insert_audit_log(
                device_id=device_id,
                job_id=job_id,
                source="GRAPH_API",
                severity="INFO" if sync_meta.ok else "WARN",
                state_at_event="BIOS_RESET_PENDING",
                http_status=sync_meta.http_status,
                graph_request_id=sync_meta.request_id,
                message="Intune Device-Sync ausgelöst; warte auf Pre-Wipe-Remediation-Callback.",
                raw_payload=sync_meta.raw_payload,
            )
            await self._set_state(job_id, device_id, "BIOS_RESET_PENDING")
        finally:
            self._active_jobs.discard(job_id)

    async def handle_bios_callback(
        self,
        *,
        device_id: str,
        job_id: str,
        intune_device_id: str,
        exit_code: int,
        bios_pw_cleared: bool,
        tpm_ready: bool,
        secure_boot: bool,
        boot_order_ok: bool,
        raw_payload: str,
    ) -> tuple[bool, str]:
        # Atomarer Guard gegen doppelte Callbacks (verhindert doppelten Wipe)
        now = utc_now_iso()
        async with get_db() as db:
            cur = await db.execute(
                """
                UPDATE orchestration_jobs
                SET state = 'WIPE_TRIGGERED', state_entered_at = ?
                WHERE id = ? AND state = 'BIOS_RESET_PENDING'
                """,
                (now, job_id),
            )
            if cur.rowcount == 1:
                await db.execute(
                    "UPDATE devices SET current_state = 'WIPE_TRIGGERED', updated_at = ? WHERE id = ?",
                    (now, device_id),
                )
                await record_state_transition(db, job_id, "WIPE_TRIGGERED", now, is_terminal=False)
            await db.commit()
            acquired = cur.rowcount == 1

        if not acquired:
            return False, "Doppelter Callback ignoriert: Job befindet sich nicht mehr in BIOS_RESET_PENDING."

        await self._cleanup_prewipe_group(device_id, job_id, "WIPE_TRIGGERED")

        checks_ok = exit_code == 0 and bios_pw_cleared and tpm_ready and secure_boot and boot_order_ok
        if not checks_ok:
            msg = (
                f"BIOS Pre-Wipe fehlgeschlagen (Exit={exit_code}, "
                f"PW_Cleared={bios_pw_cleared}, TPM={tpm_ready}, "
                f"SecureBoot={secure_boot}, BootOrder={boot_order_ok})."
            )
            await self.fail_job(
                job_id,
                device_id,
                "BIOS_OEM",
                msg,
                exit_code=exit_code,
                raw_payload=raw_payload,
            )
            return False, msg

        await insert_audit_log(
            device_id=device_id,
            job_id=job_id,
            source="CLIENT_PS",
            severity="INFO",
            state_at_event="WIPE_TRIGGERED",
            exit_code=0,
            message="BIOS Pre-Wipe & Hardware-Checks erfolgreich quittiert.",
            raw_payload=raw_payload,
        )

        wipe_meta = await graph_client.wipe_managed_device(intune_device_id)
        if not wipe_meta.ok:
            await self.fail_job(
                job_id,
                device_id,
                "GRAPH_API",
                "Intune Remote Wipe konnte nicht ausgelöst werden.",
                meta=wipe_meta,
            )
            return False, "Intune Remote Wipe fehlgeschlagen."

        await insert_audit_log(
            device_id=device_id,
            job_id=job_id,
            source="GRAPH_API",
            severity="INFO",
            state_at_event="WIPING",
            http_status=wipe_meta.http_status,
            graph_request_id=wipe_meta.request_id,
            message="Intune Remote Wipe erfolgreich ausgelöst (keepEnrollmentData=false).",
            raw_payload=wipe_meta.raw_payload,
        )
        await self._set_state(job_id, device_id, "WIPING")
        return True, "Wipe ausgelöst."

    async def reconcile_open_jobs(self) -> None:
        settings = get_settings()
        async with get_db() as db:
            async with db.execute(
                """
                SELECT j.id AS job_id, j.device_id, j.state, j.state_entered_at,
                       j.workflow_type, j.ticket_ref,
                       d.intune_device_id, d.autopilot_identity_id, d.entra_object_id, d.serial_number
                FROM orchestration_jobs j
                JOIN devices d ON d.id = j.device_id
                WHERE j.state IN ('QUEUED', 'PREFLIGHT_RUNNING', 'BIOS_RESET_PENDING', 'WIPING', 'CLEANUP_CLOUD')
                """
            ) as cur:
                jobs = [dict(r) for r in await cur.fetchall()]

        now = datetime.now(timezone.utc)
        for job in jobs:
            job_id = str(job["job_id"])
            device_id = str(job["device_id"])
            state = str(job["state"])
            entered = _parse_iso(str(job["state_entered_at"])) or now
            elapsed = (now - entered).total_seconds()

            if state in ("QUEUED", "PREFLIGHT_RUNNING"):
                asyncio.create_task(self.start_job(job_id))
            elif state == "BIOS_RESET_PENDING":
                if elapsed > settings.bios_reset_timeout_seconds:
                    await self.fail_job(
                        job_id,
                        device_id,
                        "ORCHESTRATOR",
                        f"Timeout in BIOS_RESET_PENDING nach {int(elapsed)}s (Limit: {settings.bios_reset_timeout_seconds}s).",
                    )
            elif state == "WIPING":
                if elapsed > settings.wiping_timeout_seconds:
                    await self.fail_job(
                        job_id,
                        device_id,
                        "ORCHESTRATOR",
                        f"Timeout in WIPING nach {int(elapsed)}s (Limit: {settings.wiping_timeout_seconds}s).",
                    )
                    continue
                intune_id = str(job.get("intune_device_id") or "")
                if not intune_id:
                    continue
                dev, meta = await graph_client.get_managed_device_by_id(intune_id)
                if meta.http_status == 404:
                    wf_type = str(job.get("workflow_type") or "autopilot_refurbish")
                    if wf_type == "leasing_return":
                        await self._set_state(job_id, device_id, "CLEANUP_CLOUD")
                        await self._run_leasing_cloud_cleanup(
                            job_id=job_id,
                            device_id=device_id,
                            serial=str(job.get("serial_number") or ""),
                            ticket_ref=str(job.get("ticket_ref") or ""),
                            autopilot_id=str(job.get("autopilot_identity_id") or ""),
                            entra_id=str(job.get("entra_object_id") or ""),
                        )
                    else:
                        await insert_audit_log(
                            device_id=device_id,
                            job_id=job_id,
                            source="GRAPH_API",
                            severity="INFO",
                            state_at_event="AUTOPILOT_READY",
                            http_status=404,
                            graph_request_id=meta.request_id,
                            message="Intune-Geräteobjekt bereinigt (404). Gerät bereit für WLAN Zero-Touch Autopilot.",
                        )
                        await self._set_state(job_id, device_id, "AUTOPILOT_READY", completed=True)
                        try:
                            from app.core.cmdb_writeback import trigger_auto_writeback_for_job

                            await trigger_auto_writeback_for_job(job_id, "AUTOPILOT_READY")
                        except Exception as exc:
                            logger.warning("CMDB-Writeback fehlgeschlagen: %s", exc)
                        try:
                            from app.core.notifications import send_notification

                            await send_notification(
                                event_type="SUCCESS",
                                serial=str(job.get("serial_number") or ""),
                                device_id=device_id,
                                workflow_type="autopilot_refurbish",
                                ticket_ref=str(job.get("ticket_ref") or ""),
                                message="Intune Remote Wipe abgeschlossen. Gerät ist bereit für WLAN Zero-Touch Autopilot.",
                            )
                        except Exception as exc:
                            logger.warning("Erfolgs-Benachrichtigung fehlgeschlagen: %s", exc)
            elif state == "CLEANUP_CLOUD":
                await self._run_leasing_cloud_cleanup(
                    job_id=job_id,
                    device_id=device_id,
                    serial=str(job.get("serial_number") or ""),
                    ticket_ref=str(job.get("ticket_ref") or ""),
                    autopilot_id=str(job.get("autopilot_identity_id") or ""),
                    entra_id=str(job.get("entra_object_id") or ""),
                )

        self.last_reconcile_at = utc_now_iso()
        self.last_reconcile_ok = True

    async def _run_leasing_cloud_cleanup(
        self,
        *,
        job_id: str,
        device_id: str,
        serial: str,
        ticket_ref: str,
        autopilot_id: str,
        entra_id: str,
    ) -> None:
        if autopilot_id:
            ap_meta = await graph_client.delete_autopilot_identity(autopilot_id)
            if not ap_meta.ok:
                await self.fail_job(
                    job_id,
                    device_id,
                    "GRAPH_API",
                    f"Autopilot-Identität ({autopilot_id}) konnte nicht gelöscht werden.",
                    meta=ap_meta,
                )
                return
            async with get_db() as db:
                await db.execute("UPDATE devices SET cleanup_autopilot_done = 1, updated_at = ? WHERE id = ?", (utc_now_iso(), device_id))
                await db.commit()
            await insert_audit_log(
                device_id=device_id,
                job_id=job_id,
                source="GRAPH_API",
                severity="INFO",
                state_at_event="CLEANUP_CLOUD",
                http_status=ap_meta.http_status,
                graph_request_id=ap_meta.request_id,
                message=f"Autopilot-Identität {autopilot_id} gelöscht (idempotent).",
            )

        if entra_id:
            en_meta = await graph_client.delete_entra_device(entra_id)
            if not en_meta.ok:
                await self.fail_job(
                    job_id,
                    device_id,
                    "GRAPH_API",
                    f"Entra-Geräteobjekt ({entra_id}) konnte nicht gelöscht werden.",
                    meta=en_meta,
                )
                return
            async with get_db() as db:
                await db.execute("UPDATE devices SET cleanup_entra_done = 1, updated_at = ? WHERE id = ?", (utc_now_iso(), device_id))
                await db.commit()
            await insert_audit_log(
                device_id=device_id,
                job_id=job_id,
                source="GRAPH_API",
                severity="INFO",
                state_at_event="CLEANUP_CLOUD",
                http_status=en_meta.http_status,
                graph_request_id=en_meta.request_id,
                message=f"Entra-Geräteobjekt {entra_id} gelöscht (idempotent).",
            )

        await self._set_state(job_id, device_id, "LEASING_RETURN_READY", completed=True)
        await insert_audit_log(
            device_id=device_id,
            job_id=job_id,
            source="ORCHESTRATOR",
            severity="INFO",
            state_at_event="LEASING_RETURN_READY",
            message="Leasing-Rückgabe vollständig abgeschlossen (Intune, Autopilot & Entra bereinigt).",
        )
        try:
            from app.core.cmdb_writeback import trigger_auto_writeback_for_job

            await trigger_auto_writeback_for_job(job_id, "LEASING_RETURN_READY")
        except Exception as exc:
            logger.warning("CMDB-Writeback fehlgeschlagen: %s", exc)
        try:
            from app.core.notifications import send_notification

            await send_notification(
                event_type="SUCCESS",
                serial=serial,
                device_id=device_id,
                workflow_type="leasing_return",
                ticket_ref=ticket_ref,
                message="Leasing-Rückgabe abgeschlossen (Intune, Autopilot & Entra ID bereinigt).",
            )
        except Exception as exc:
            logger.warning("Leasing-Erfolgsbenachrichtigung fehlgeschlagen: %s", exc)


state_machine = StateMachine()
