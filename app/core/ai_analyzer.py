import json
import re
import uuid

import httpx

from app.database import get_db, insert_audit_log, utc_now_iso
from app.security import get_secret_config

_RE_BEARER = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9\-._~+/]+=*")
_RE_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
_RE_API_KEY = re.compile(r"(?i)(x-api-key|api-key|client_secret|bios_admin_pw|password)\s*[:=]\s*[\"']?[^\s\"',}]+[\"']?")
_RE_EMAIL = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")


def redact_sensitive_data(text: str | None) -> str:
    if not text:
        return ""
    masked = _RE_BEARER.sub(r"\1[REDACTED_SECRET]", text)
    masked = _RE_JWT.sub("[REDACTED_JWT]", masked)
    masked = _RE_API_KEY.sub(r"\1=[REDACTED_SECRET]", masked)
    masked = _RE_EMAIL.sub("[REDACTED_UPN]", masked)
    return masked


class AiAnalyzer:
    async def diagnose_job(self, job_id: str, audit_log_id: int | None = None) -> dict | None:
        api_key = await get_secret_config("openai_api_key")
        if not api_key:
            return None

        ai_provider = await get_secret_config("ai_provider") or "openai"
        model_name = await get_secret_config("openai_model") or "gpt-4o-mini"

        async with get_db() as db:
            async with db.execute(
                "SELECT device_id, state FROM orchestration_jobs WHERE id = ?",
                (job_id,),
            ) as cur:
                job = await cur.fetchone()
            if not job:
                return None

            async with db.execute(
                """
                SELECT id, timestamp, source, severity, state_at_event,
                       http_status, graph_request_id, exit_code, message, raw_payload
                FROM audit_logs
                WHERE job_id = ?
                ORDER BY id DESC
                LIMIT 10
                """,
                (job_id,),
            ) as cur:
                logs = [dict(r) for r in await cur.fetchall()]

        if not logs:
            return None

        target_log_id = audit_log_id or logs[0]["id"]
        sanitized_logs = []
        for entry in reversed(logs):
            sanitized_logs.append(
                {
                    "timestamp": entry["timestamp"],
                    "source": entry["source"],
                    "severity": entry["severity"],
                    "state": entry["state_at_event"],
                    "http_status": entry["http_status"],
                    "graph_request_id": entry["graph_request_id"],
                    "exit_code": entry["exit_code"],
                    "message": redact_sensitive_data(entry["message"]),
                    "raw_payload": redact_sensitive_data(entry["raw_payload"])[:1500],
                }
            )

        system_prompt = (
            "Du bist ein Microsoft Intune, Autopilot und OEM-BIOS Experte. "
            "Analysiere die folgenden anonymisierten Audit-Logs und antworte strikt als JSON-Objekt "
            'mit den Feldern "root_cause" (kurze, präzise Ursache auf Deutsch) und '
            '"recommended_action" (konkrete Handlungsanweisung für den IT-Admin auf Deutsch).'
        )
        user_prompt = json.dumps(sanitized_logs, ensure_ascii=False)

        try:
            async with httpx.AsyncClient(trust_env=True, timeout=30.0) as client:
                if ai_provider == "azure_openai":
                    endpoint = (await get_secret_config("azure_openai_endpoint")).rstrip("/")
                    deployment = await get_secret_config("azure_openai_deployment")
                    url = f"{endpoint}/openai/deployments/{deployment}/chat/completions?api-version=2024-08-01-preview"
                    headers = {"api-key": api_key, "Content-Type": "application/json"}
                    body = {
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.1,
                    }
                    used_model = f"azure:{deployment}"
                else:
                    url = "https://api.openai.com/v1/chat/completions"
                    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
                    body = {
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.1,
                    }
                    used_model = model_name

                resp = await client.post(url, headers=headers, json=body)
                if resp.status_code != 200:
                    await insert_audit_log(
                        device_id=str(job["device_id"]),
                        job_id=job_id,
                        source="ORCHESTRATOR",
                        severity="WARN",
                        state_at_event=str(job["state"]),
                        http_status=resp.status_code,
                        message="KI-Fehleranalyse konnte nicht abgerufen werden.",
                        raw_payload=redact_sensitive_data(resp.text[:500]),
                    )
                    return None

                content = resp.json()["choices"][0]["message"]["content"]
                parsed = json.loads(content)
                root_cause = str(parsed.get("root_cause", "Unbekannte Ursache"))
                recommended_action = str(parsed.get("recommended_action", "Logs manuell prüfen."))
        except Exception as exc:
            await insert_audit_log(
                device_id=str(job["device_id"]),
                job_id=job_id,
                source="ORCHESTRATOR",
                severity="WARN",
                state_at_event=str(job["state"]),
                message=f"KI-Diagnose fehlgeschlagen: {exc}",
            )
            return None

        diag_id = str(uuid.uuid4())
        now = utc_now_iso()
        async with get_db() as db:
            await db.execute(
                """
                INSERT INTO ai_diagnoses (id, job_id, audit_log_id, model_used, root_cause, recommended_action, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (diag_id, job_id, target_log_id, used_model, root_cause, recommended_action, now),
            )
            if job["state"] == "FAILED":
                await db.execute(
                    "UPDATE orchestration_jobs SET state = 'AI_DIAGNOSED', state_entered_at = ? WHERE id = ?",
                    (now, job_id),
                )
                await db.execute(
                    "UPDATE devices SET current_state = 'AI_DIAGNOSED', updated_at = ? WHERE id = ?",
                    (now, str(job["device_id"])),
                )
            await db.commit()

        return {
            "id": diag_id,
            "model_used": used_model,
            "root_cause": root_cause,
            "recommended_action": recommended_action,
            "created_at": now,
        }


ai_analyzer = AiAnalyzer()
