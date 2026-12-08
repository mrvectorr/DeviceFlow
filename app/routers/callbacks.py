import json
import re

from fastapi import APIRouter, Header, HTTPException, status
from pydantic import BaseModel, Field

from app.core.state_machine import state_machine
from app.database import get_db, get_integration_profile, insert_audit_log
from app.security import constant_time_compare, get_secret_config

router = APIRouter(prefix="/api/v1", tags=["callbacks"])


class BiosSecretRequest(BaseModel):
    serial_number: str = Field(..., min_length=3, max_length=64)


class BiosCallbackPayload(BaseModel):
    serial_number: str = Field(..., min_length=3, max_length=64)
    azure_ad_device_id: str = Field(..., min_length=8, max_length=64)
    manufacturer: str = Field(default="")
    exit_code: int
    bios_pw_cleared: bool
    tpm_ready: bool
    secure_boot: bool
    boot_order_ok: bool
    hardware_hash_sha256: str = Field(default="")
    details: str = Field(default="")


def _extract_cn_value(subject: str | None) -> str:
    if not subject:
        return ""
    match = re.search(r"CN=([^,]+)", subject, re.IGNORECASE)
    return match.group(1).strip() if match else subject.strip()


@router.post("/client/bios-secret")
async def get_jit_bios_secret(
    payload: BiosSecretRequest,
    x_client_cert_cn: str | None = Header(default=None, alias="X-Client-Cert-CN"),
):
    profile = await get_integration_profile()
    if profile.get("bios_mode") != "mtls_jit":
        raise HTTPException(status_code=403, detail="Modus B (mTLS JiT) ist nicht aktiviert.")

    cert_cn = _extract_cn_value(x_client_cert_cn)
    serial = payload.serial_number.strip().upper()
    if not cert_cn or serial not in cert_cn.upper():
        raise HTTPException(status_code=401, detail="Gültiges mTLS-Client-Zertifikat mit passendem CN erforderlich.")

    async with get_db() as db:
        async with db.execute(
            """
            SELECT j.id AS job_id, d.id AS device_id, d.current_state
            FROM orchestration_jobs j
            JOIN devices d ON d.id = j.device_id
            WHERE d.serial_number = ? AND j.state = 'BIOS_RESET_PENDING'
            ORDER BY j.created_at DESC
            LIMIT 1
            """,
            (serial,),
        ) as cur:
            row = await cur.fetchone()

    if not row:
        raise HTTPException(
            status_code=403,
            detail="Gerät befindet sich nicht im Zustand BIOS_RESET_PENDING.",
        )

    bios_pw = await get_secret_config("bios_admin_pw")
    await insert_audit_log(
        device_id=str(row["device_id"]),
        job_id=str(row["job_id"]),
        source="CLIENT_PS",
        severity="INFO",
        state_at_event="BIOS_RESET_PENDING",
        http_status=200,
        message=f"mTLS JiT BIOS-Passwort-Abruf autorisiert (CN={cert_cn}).",
    )
    return {"bios_admin_pw": bios_pw}


@router.post("/callbacks/bios")
async def receive_bios_callback(
    payload: BiosCallbackPayload,
    x_client_cert_cn: str | None = Header(default=None, alias="X-Client-Cert-CN"),
):
    profile = await get_integration_profile()
    serial = payload.serial_number.strip().upper()

    if profile.get("bios_mode") == "mtls_jit":
        cert_cn = _extract_cn_value(x_client_cert_cn)
        if not cert_cn or serial not in cert_cn.upper():
            raise HTTPException(status_code=401, detail="mTLS-Zertifikat fehlt oder CN stimmt nicht mit Seriennummer überein.")

    async with get_db() as db:
        async with db.execute(
            """
            SELECT j.id AS job_id, d.id AS device_id, d.intune_device_id, d.azure_ad_device_id
            FROM orchestration_jobs j
            JOIN devices d ON d.id = j.device_id
            WHERE d.serial_number = ? AND j.state = 'BIOS_RESET_PENDING'
            ORDER BY j.created_at DESC
            LIMIT 1
            """,
            (serial,),
        ) as cur:
            row = await cur.fetchone()

    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Kein aktiver Job im Zustand BIOS_RESET_PENDING für diese Seriennummer.",
        )

    expected_aad_id = str(row["azure_ad_device_id"] or "").lower()
    if not expected_aad_id or not constant_time_compare(payload.azure_ad_device_id.strip().lower(), expected_aad_id):
        raise HTTPException(status_code=403, detail="azureADDeviceId stimmt nicht mit dem registrierten Gerät überein.")

    raw_json = json.dumps(payload.model_dump(), ensure_ascii=False)
    ok, msg = await state_machine.handle_bios_callback(
        device_id=str(row["device_id"]),
        job_id=str(row["job_id"]),
        intune_device_id=str(row["intune_device_id"] or ""),
        exit_code=payload.exit_code,
        bios_pw_cleared=payload.bios_pw_cleared,
        tpm_ready=payload.tpm_ready,
        secure_boot=payload.secure_boot,
        boot_order_ok=payload.boot_order_ok,
        raw_payload=raw_json,
    )
    return {"ok": ok, "message": msg, "job_id": row["job_id"]}
