import httpx

from app.config import get_settings
from app.core.ai_analyzer import redact_sensitive_data
from app.database import get_integration_profile, utc_now_iso
from app.i18n import t


async def send_notification(
    *,
    event_type: str,
    serial: str,
    device_id: str | None,
    message: str,
    ticket_ref: str = "",
    workflow_type: str = "autopilot_refurbish",
    webhook_url_override: str | None = None,
) -> tuple[bool, int | None, str]:
    profile = await get_integration_profile()
    url = (webhook_url_override if webhook_url_override is not None else profile.get("notify_webhook_url", "")).strip()
    if not url:
        return False, None, "Keine Benachrichtigungs-Webhook-URL konfiguriert."

    if webhook_url_override is None:
        if event_type == "ERROR" and not profile.get("notify_on_error", True):
            return False, None, "Fehler-Benachrichtigungen deaktiviert."
        if event_type == "SUCCESS" and not profile.get("notify_on_success", False):
            return False, None, "Erfolgs-Benachrichtigungen deaktiviert."

    lang = profile.get("notify_lang", "de")
    if lang not in ("de", "en"):
        lang = "de"

    base_url = get_settings().app_base_url.rstrip("/")
    detail_url = f"{base_url}/devices/{device_id}" if device_id else base_url
    clean_msg = redact_sensitive_data(message)

    if event_type == "ERROR":
        title = t("notify.error_title", lang, serial=serial)
        accent = "attention"
    elif event_type == "SUCCESS":
        title_key = "notify.leasing_ready_title" if workflow_type == "leasing_return" else "notify.refurbish_ready_title"
        title = t(title_key, lang, serial=serial)
        accent = "good"
    else:
        title = t("notify.test_title", lang)
        accent = "accent"

    card_payload = {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": [
                        {
                            "type": "TextBlock",
                            "text": title,
                            "weight": "Bolder",
                            "size": "Medium",
                            "color": accent,
                        },
                        {
                            "type": "FactSet",
                            "facts": [
                                {"title": t("table.serial", lang), "value": serial},
                                {"title": t("table.workflow", lang), "value": t(f"workflow.{workflow_type}", lang)},
                                {"title": t("table.ticket", lang), "value": ticket_ref or "–"},
                                {"title": t("table.updated", lang), "value": utc_now_iso()},
                            ],
                        },
                        {
                            "type": "TextBlock",
                            "text": clean_msg,
                            "wrap": True,
                        },
                    ],
                    "actions": [
                        {
                            "type": "Action.OpenUrl",
                            "title": t("notify.open_dashboard", lang),
                            "url": detail_url,
                        }
                    ],
                },
            }
        ],
    }

    try:
        async with httpx.AsyncClient(trust_env=True, timeout=10.0) as client:
            resp = await client.post(url, json=card_payload)
            if 200 <= resp.status_code < 300:
                return True, resp.status_code, f"Webhook HTTP {resp.status_code}"
            return False, resp.status_code, f"Webhook HTTP {resp.status_code}: {resp.text[:200]}"
    except httpx.HTTPError as exc:
        return False, None, f"Webhook error: {exc}"
