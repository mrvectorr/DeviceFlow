import asyncio
import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.database import get_db, get_integration_profile, insert_audit_log, utc_now_iso
from app.security import constant_time_compare, sha256_hex

router = APIRouter(prefix="/api/v1/webhooks", tags=["webhooks"])


@router.post("/itsm/{provider}", status_code=status.HTTP_202_ACCEPTED)
async def receive_itsm_return_webhook(
    provider: str,
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    profile = await get_integration_profile()
    if not profile["setup_completed"]:
        raise HTTPException(status_code=503, detail="Orchestrator setup not completed.")

    expected_hash = profile.get("webhook_api_key_hash", "")
    if not x_api_key or not expected_hash or not constant_time_compare(sha256_hex(x_api_key), expected_hash):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key.")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")

    serial = str(body.get("serial_number") or "").strip().upper()
    if len(serial) < 3 or len(serial) > 64:
        raise HTTPException(status_code=422, detail="serial_number (3-64 chars) is required.")

    ticket_ref_raw = body.get("ticket_ref")
    ticket_ref = str(ticket_ref_raw).strip() if ticket_ref_raw is not None and str(ticket_ref_raw).strip() else None
    rental_slip = str(body.get("rental_slip_number") or "").strip() or None
    lease_end = str(body.get("lease_end_date") or "").strip()[:10] or None
    cmdb_asset_id = str(body.get("cmdb_asset_id") or body.get("asset_id") or "").strip() or None
    target_group_tag = str(body.get("target_group_tag") or "").strip() or None

    # CMDB-Status-Mapping prüfen
    status_field = str(profile.get("cmdb_status_field") or "cmdb_status").strip()
    incoming_status = str(body.get(status_field) or body.get("cmdb_status") or "").strip()

    workflow_type = str(body.get("workflow_type") or "").strip()
    if incoming_status:
        refurb_list = [s.strip().lower() for s in profile.get("cmdb_refurbish_statuses", []) if s.strip()]
        leasing_list = [s.strip().lower() for s in profile.get("cmdb_leasing_statuses", []) if s.strip()]
        if incoming_status.lower() in leasing_list:
            workflow_type = "leasing_return"
        elif incoming_status.lower() in refurb_list:
            workflow_type = "autopilot_refurbish"
        else:
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={
                    "status": "ignored",
                    "reason": f"Unmapped CMDB status '{incoming_status}'",
                    "serial_number": serial,
                },
            )
    elif workflow_type not in ("autopilot_refurbish", "leasing_return"):
        workflow_type = "autopilot_refurbish"

    if not idempotency_key:
        utc_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        idempotency_key = sha256_hex(f"{provider}:{ticket_ref or ''}:{serial}:{workflow_type}:{utc_day}")

    auto_start = (
        bool(profile.get("auto_start_leasing", False))
        if workflow_type == "leasing_return"
        else bool(profile.get("auto_start_refurbish", True))
    )
    initial_state = "QUEUED" if auto_start else "PENDING_APPROVAL"

    now = utc_now_iso()
    raw_body = json.dumps(body, ensure_ascii=False)

    async with get_db() as db:
        async with db.execute(
            "SELECT id, device_id, state FROM orchestration_jobs WHERE idempotency_key = ?",
            (idempotency_key,),
        ) as cur:
            existing_job = await cur.fetchone()
        if existing_job:
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={
                    "status": "duplicate_ignored",
                    "job_id": existing_job["id"],
                    "device_serial": serial,
                    "current_state": existing_job["state"],
                },
            )

        async with db.execute("SELECT id FROM devices WHERE serial_number = ?", (serial,)) as cur:
            dev = await cur.fetchone()

        if dev:
            device_id = str(dev["id"])
            await db.execute(
                """
                UPDATE devices SET
                    current_state = ?, workflow_type = ?,
                    rental_slip_number = COALESCE(?, rental_slip_number),
                    lease_end_date = COALESCE(?, lease_end_date),
                    cmdb_asset_id = COALESCE(?, cmdb_asset_id),
                    target_group_tag = COALESCE(?, target_group_tag),
                    updated_at = ?
                WHERE id = ?
                """,
                (initial_state, workflow_type, rental_slip, lease_end, cmdb_asset_id, target_group_tag, now, device_id),
            )
        else:
            device_id = str(uuid.uuid4())
            await db.execute(
                """
                INSERT INTO devices (
                    id, serial_number, current_state, workflow_type,
                    rental_slip_number, lease_end_date, cmdb_asset_id, target_group_tag, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (device_id, serial, initial_state, workflow_type, rental_slip, lease_end, cmdb_asset_id, target_group_tag, now),
            )

        job_id = str(uuid.uuid4())
        await db.execute(
            """
            INSERT INTO orchestration_jobs (
                id, device_id, idempotency_key, ticket_ref, state, state_entered_at,
                workflow_type, rental_slip_number, lease_end_date, cmdb_asset_id, target_group_tag, triggered_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                device_id,
                idempotency_key,
                ticket_ref,
                initial_state,
                now,
                workflow_type,
                rental_slip,
                lease_end,
                cmdb_asset_id,
                target_group_tag,
                f"ITIL:{provider}",
                now,
            ),
        )
        await db.commit()

    await insert_audit_log(
        device_id=device_id,
        job_id=job_id,
        source="ITIL_WEBHOOK",
        severity="INFO",
        state_at_event=initial_state,
        http_status=202,
        message=f"Webhook ({provider}, {workflow_type}) empfangen. Status={initial_state}, Ticket={ticket_ref or '–'}",
        raw_payload=raw_body,
    )

    if auto_start:
        from app.core.state_machine import state_machine

        asyncio.create_task(state_machine.start_job(job_id))

    base_url = get_settings().app_base_url.rstrip("/")
    return {
        "status": "accepted",
        "job_id": job_id,
        "device_serial": serial,
        "workflow_type": workflow_type,
        "current_state": initial_state,
        "idempotency_key": idempotency_key,
        "dashboard_url": f"{base_url}/devices/{device_id}",
    }
