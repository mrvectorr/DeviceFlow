import base64
import json
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from app.core.ai_analyzer import redact_sensitive_data
from app.database import get_db, get_integration_profile, insert_audit_log, utc_now_iso
from app.security import get_secret_config

CMDB_WRITEBACK_PRESETS: dict[str, dict[str, str]] = {
    "freshservice": {
        "name": "Freshservice",
        "method": "PUT",
        "url": "https://domain.freshservice.com/api/v2/assets/{cmdb_asset_id}",
        "payload": '{"asset":{"impact":"low","usage_type":"permanent","description":"Status: {{target_status}} ({{serial_number}})"}}',
    },
    "servicenow": {
        "name": "ServiceNow",
        "method": "PATCH",
        "url": "https://instance.service-now.com/api/now/table/alm_hardware/{cmdb_asset_id}",
        "payload": '{"install_status":"{{target_status}}","serial_number":"{{serial_number}}","comments":"Autopilot: {{workflow_type}} ({{completed_at}})"}',
    },
    "jira_assets": {
        "name": "Jira Assets",
        "method": "PUT",
        "url": "https://api.atlassian.com/jsm/assets/workspace/WORKSPACE_ID/v1/object/{cmdb_asset_id}",
        "payload": '{"attributes":[{"objectTypeAttributeId":"STATUS_ATTR_ID","objectAttributeValues":[{"value":"{{target_status}}"}]}]}',
    },
    "snipeit": {
        "name": "Snipe-IT",
        "method": "PATCH",
        "url": "https://snipeit.example.com/api/v1/hardware/{cmdb_asset_id}",
        "payload": '{"status_id":"{{target_status}}","notes":"Serial: {{serial_number}}, Slip: {{rental_slip_number}}"}',
    },
    "generic": {
        "name": "Generischer REST-Endpoint",
        "method": "PATCH",
        "url": "https://cmdb.example.com/api/assets/{serial_number}",
        "payload": '{"status":"{{target_status}}","serial_number":"{{serial_number}}","cmdb_asset_id":"{{cmdb_asset_id}}","workflow_type":"{{workflow_type}}","rental_slip_number":"{{rental_slip_number}}","completed_at":"{{completed_at}}"}',
    },
}


@dataclass
class WritebackResult:
    ok: bool
    simulated: bool = False
    http_status: int | None = None
    target_url: str = ""
    detail: str = ""


def _json_escape(value: str) -> str:
    # Gibt einen sicher JSON-escapten String ohne äußere Anführungszeichen zurück
    return json.dumps(value)[1:-1]


def render_writeback_url(template_url: str, *, serial_number: str, cmdb_asset_id: str) -> str:
    url = template_url.strip()
    url = url.replace("{serial_number}", quote(serial_number, safe=""))
    url = url.replace("{cmdb_asset_id}", quote(cmdb_asset_id, safe=""))
    return url


def render_writeback_payload(
    template: str,
    *,
    target_status: str,
    serial_number: str,
    cmdb_asset_id: str,
    workflow_type: str,
    rental_slip_number: str,
    completed_at: str,
) -> str:
    replacements = {
        "{{target_status}}": _json_escape(target_status),
        "{{serial_number}}": _json_escape(serial_number),
        "{{cmdb_asset_id}}": _json_escape(cmdb_asset_id),
        "{{workflow_type}}": _json_escape(workflow_type),
        "{{rental_slip_number}}": _json_escape(rental_slip_number),
        "{{completed_at}}": _json_escape(completed_at),
    }
    rendered = template
    for placeholder, val in replacements.items():
        rendered = rendered.replace(placeholder, val)
    return rendered


async def send_cmdb_writeback(
    *,
    target_status: str,
    serial_number: str,
    device_id: str | None = None,
    job_id: str | None = None,
    cmdb_asset_id: str = "",
    workflow_type: str = "autopilot_refurbish",
    rental_slip_number: str = "",
    completed_at: str = "",
    is_dry_run: bool = False,
    state_at_event: str = "AUTOPILOT_READY",
    override_cfg: dict | None = None,
) -> WritebackResult:
    profile = await get_integration_profile()
    cfg = override_cfg or profile

    if not override_cfg and not cfg.get("cmdb_writeback_enabled", False):
        return WritebackResult(ok=False, detail="CMDB-Writeback deaktiviert.")

    target_status = target_status.strip()
    if not target_status:
        return WritebackResult(ok=False, detail="Kein Ziel-Status konfiguriert.")

    raw_url = str(cfg.get("cmdb_writeback_url") or "").strip()
    if not raw_url:
        return WritebackResult(ok=False, detail="CMDB-Writeback-URL fehlt.")

    method = str(cfg.get("cmdb_writeback_method") or "PATCH").upper()
    if method not in ("PATCH", "PUT", "POST"):
        method = "PATCH"

    url = render_writeback_url(raw_url, serial_number=serial_number, cmdb_asset_id=cmdb_asset_id or "")
    tpl = str(cfg.get("cmdb_writeback_payload_template") or '{"status":"{{target_status}}","serial_number":"{{serial_number}}"}')
    payload_str = render_writeback_payload(
        tpl,
        target_status=target_status,
        serial_number=serial_number,
        cmdb_asset_id=cmdb_asset_id or "",
        workflow_type=workflow_type,
        rental_slip_number=rental_slip_number or "",
        completed_at=completed_at or utc_now_iso(),
    )

    if not override_cfg and (is_dry_run or profile.get("dry_run_mode", False)):
        if device_id:
            await insert_audit_log(
                device_id=device_id,
                job_id=job_id,
                source="CMDB_WRITEBACK_SIMULATED",
                severity="WARN",
                state_at_event=state_at_event,
                http_status=200,
                message=f"DRY-RUN CMDB-Writeback simuliert: {method} {url} -> Status '{target_status}'",
                raw_payload=redact_sensitive_data(payload_str),
            )
        return WritebackResult(ok=True, simulated=True, http_status=200, target_url=url, detail="Dry-Run simuliert.")

    auth_type = str(cfg.get("cmdb_writeback_auth_type") or "none").lower()
    auth_header = str(cfg.get("cmdb_writeback_auth_header") or "X-API-Key").strip() or "X-API-Key"
    secret = str(cfg.get("override_secret") or "") if override_cfg and cfg.get("override_secret") else await get_secret_config("cmdb_writeback_secret")

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if secret:
        if auth_type == "bearer":
            headers["Authorization"] = f"Bearer {secret}"
        elif auth_type == "api_key_header":
            headers[auth_header] = secret
        elif auth_type == "basic":
            encoded = base64.b64encode(secret.encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {encoded}"

    try:
        json_obj = json.loads(payload_str)
    except json.JSONDecodeError as exc:
        err_msg = f"Ungültiges JSON-Payload-Template: {exc}"
        if device_id:
            await insert_audit_log(
                device_id=device_id,
                job_id=job_id,
                source="CMDB_WRITEBACK_FAILED",
                severity="ERROR",
                state_at_event=state_at_event,
                message=err_msg,
                raw_payload=redact_sensitive_data(payload_str),
            )
        return WritebackResult(ok=False, target_url=url, detail=err_msg)

    try:
        async with httpx.AsyncClient(trust_env=True, timeout=15.0) as client:
            resp = await client.request(method, url, headers=headers, json=json_obj)
            clean_resp = redact_sensitive_data(resp.text[:500])
            if 200 <= resp.status_code < 300:
                if device_id:
                    await insert_audit_log(
                        device_id=device_id,
                        job_id=job_id,
                        source="CMDB_WRITEBACK_OK",
                        severity="INFO",
                        state_at_event=state_at_event,
                        http_status=resp.status_code,
                        message=f"CMDB-Status '{target_status}' erfolgreich gesendet ({method} {url}).",
                        raw_payload=clean_resp,
                    )
                return WritebackResult(ok=True, http_status=resp.status_code, target_url=url, detail=f"HTTP {resp.status_code} OK")

            err_msg = f"CMDB-Writeback fehlgeschlagen (HTTP {resp.status_code}) für Status '{target_status}'."
            if device_id:
                await insert_audit_log(
                    device_id=device_id,
                    job_id=job_id,
                    source="CMDB_WRITEBACK_FAILED",
                    severity="ERROR",
                    state_at_event=state_at_event,
                    http_status=resp.status_code,
                    message=err_msg,
                    raw_payload=clean_resp,
                )
            return WritebackResult(ok=False, http_status=resp.status_code, target_url=url, detail=f"{err_msg} {clean_resp}")
    except httpx.HTTPError as exc:
        err_msg = f"CMDB-Writeback Netzwerk-/TLS-Fehler: {exc}"
        if device_id:
            await insert_audit_log(
                device_id=device_id,
                job_id=job_id,
                source="CMDB_WRITEBACK_FAILED",
                severity="ERROR",
                state_at_event=state_at_event,
                message=err_msg,
            )
        return WritebackResult(ok=False, target_url=url, detail=err_msg)


async def trigger_auto_writeback_for_job(job_id: str, final_state: str) -> None:
    if final_state not in ("AUTOPILOT_READY", "LEASING_RETURN_READY"):
        return
    profile = await get_integration_profile()
    if not profile.get("cmdb_writeback_enabled", False):
        return

    target_status = (
        str(profile.get("cmdb_writeback_status_leasing") or "").strip()
        if final_state == "LEASING_RETURN_READY"
        else str(profile.get("cmdb_writeback_status_refurbish") or "").strip()
    )
    if not target_status:
        return

    async with get_db() as db:
        async with db.execute(
            """
            SELECT j.id AS job_id, j.device_id, j.workflow_type, j.is_dry_run,
                   j.completed_at, j.cmdb_asset_id, j.rental_slip_number,
                   d.serial_number, d.cmdb_asset_id AS dev_asset_id, d.rental_slip_number AS dev_slip
            FROM orchestration_jobs j
            JOIN devices d ON d.id = j.device_id
            WHERE j.id = ?
            """,
            (job_id,),
        ) as cur:
            row = await cur.fetchone()
    if not row:
        return

    await send_cmdb_writeback(
        target_status=target_status,
        serial_number=str(row["serial_number"]),
        device_id=str(row["device_id"]),
        job_id=str(row["job_id"]),
        cmdb_asset_id=str(row["cmdb_asset_id"] or row["dev_asset_id"] or ""),
        workflow_type=str(row["workflow_type"] or "autopilot_refurbish"),
        rental_slip_number=str(row["rental_slip_number"] or row["dev_slip"] or ""),
        completed_at=str(row["completed_at"] or utc_now_iso()),
        is_dry_run=bool(row["is_dry_run"]),
        state_at_event=final_state,
    )
