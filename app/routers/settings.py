import json
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import get_settings
from app.core.cmdb_writeback import CMDB_WRITEBACK_PRESETS, send_cmdb_writeback
from app.core.datetime_utils import (
    ALLOWED_DATETIME_FORMAT_KEYS,
    ALLOWED_DATETIME_FORMATS,
    ALLOWED_TIMEZONES,
    set_active_datetime_config,
)
from app.core.itil_presets import ITIL_PRESETS
from app.core.notifications import send_notification
from app.core.demo_seeder import clean_demo_data, get_demo_count, seed_demo_data
from app.core.retention import clamp_retention_days, cleanup_expired_records
from app.database import get_db, get_integration_profile, get_user_prefs, upsert_user_prefs, utc_now_iso
from app.i18n import get_request_lang, t
from app.routers.ui import get_admin_session, require_admin_csrf
from app.security import get_secret_config, set_secret_config
from app.templating import templates

router = APIRouter(prefix="/settings", tags=["settings"])


def _require_admin_role(session: dict) -> None:
    if session.get("role", "admin") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Nur Benutzer mit Rolle 'admin' dürfen Einstellungen ändern.",
        )


@router.get("", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    saved: int = 0,
    demo_seeded: int = 0,
    demo_cleaned: int = 0,
    demo_n: int = 0,
):
    session = get_admin_session(request)
    if not session:
        return RedirectResponse(url="/auth/login", status_code=status.HTTP_302_FOUND)
    _require_admin_role(session)

    prefs = await get_user_prefs(str(session.get("user", "")))
    lang = get_request_lang(request, prefs["preferred_lang"])
    theme = request.cookies.get("ui_theme") or prefs["preferred_theme"]
    profile = await get_integration_profile()
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "lang": lang,
            "theme": theme,
            "session": session,
            "profile": profile,
            "presets": ITIL_PRESETS,
            "writeback_presets": CMDB_WRITEBACK_PRESETS,
            "allowed_timezones": ALLOWED_TIMEZONES,
            "allowed_datetime_formats": ALLOWED_DATETIME_FORMATS,
            "app_base_url": get_settings().app_base_url.rstrip("/"),
            "saved": bool(saved),
            "demo_count": await get_demo_count(),
            "demo_seeded": bool(demo_seeded),
            "demo_cleaned": bool(demo_cleaned),
            "demo_n": demo_n,
            "tenant_id": await get_secret_config("azure_tenant_id"),
            "client_id": await get_secret_config("azure_client_id"),
            "admin_group_object_id": await get_secret_config("admin_group_object_id"),
            "helpdesk_group_object_id": await get_secret_config("helpdesk_group_object_id"),
            "ai_provider": await get_secret_config("ai_provider") or "openai",
            "openai_model": await get_secret_config("openai_model") or "gpt-4o-mini",
            "azure_openai_endpoint": await get_secret_config("azure_openai_endpoint"),
            "azure_openai_deployment": await get_secret_config("azure_openai_deployment"),
        },
    )


@router.post("/test-webhook", response_class=HTMLResponse)
async def settings_test_webhook(
    request: Request,
    csrf_token: Annotated[str, Form()],
    notify_webhook_url: Annotated[str, Form()] = "",
):
    session = require_admin_csrf(request, csrf_token)
    _require_admin_role(session)

    ok, _, detail = await send_notification(
        event_type="TEST",
        serial="TEST-0001",
        device_id=None,
        message=f"Test-Benachrichtigung ausgelöst durch {session.get('user', 'Admin')}.",
        ticket_ref="TEST-WEBHOOK",
        webhook_url_override=notify_webhook_url,
    )
    if ok:
        return HTMLResponse(
            f'<div class="p-3 rounded-lg bg-emerald-50 dark:bg-emerald-950/60 border border-emerald-300 dark:border-emerald-700 text-emerald-800 dark:text-emerald-200 text-sm">{detail}</div>'
        )
    return HTMLResponse(
        f'<div class="p-3 rounded-lg bg-rose-50 dark:bg-rose-950/60 border border-rose-300 dark:border-rose-700 text-rose-800 dark:text-rose-200 text-sm">{detail}</div>'
    )


@router.post("/test-cmdb-writeback", response_class=HTMLResponse)
async def settings_test_cmdb_writeback(
    request: Request,
    csrf_token: Annotated[str, Form()],
    cmdb_writeback_method: Annotated[str, Form()] = "PATCH",
    cmdb_writeback_url: Annotated[str, Form()] = "",
    cmdb_writeback_auth_type: Annotated[str, Form()] = "none",
    cmdb_writeback_auth_header: Annotated[str, Form()] = "X-API-Key",
    cmdb_writeback_secret: Annotated[str, Form()] = "",
    cmdb_writeback_payload_template: Annotated[str, Form()] = "",
    cmdb_writeback_status_refurbish: Annotated[str, Form()] = "Bereit",
):
    session = require_admin_csrf(request, csrf_token)
    _require_admin_role(session)

    res = await send_cmdb_writeback(
        target_status=cmdb_writeback_status_refurbish.strip() or "Bereit",
        serial_number="TEST-0001",
        cmdb_asset_id="ASSET-TEST-1",
        workflow_type="autopilot_refurbish",
        override_cfg={
            "cmdb_writeback_enabled": True,
            "cmdb_writeback_method": cmdb_writeback_method,
            "cmdb_writeback_url": cmdb_writeback_url,
            "cmdb_writeback_auth_type": cmdb_writeback_auth_type,
            "cmdb_writeback_auth_header": cmdb_writeback_auth_header,
            "override_secret": cmdb_writeback_secret.strip(),
            "cmdb_writeback_payload_template": cmdb_writeback_payload_template,
        },
    )
    if res.ok:
        return HTMLResponse(
            f'<div class="p-3 rounded-lg bg-emerald-50 dark:bg-emerald-950/60 border border-emerald-300 dark:border-emerald-700 text-emerald-800 dark:text-emerald-200 text-sm">{res.detail} ({res.target_url})</div>'
        )
    return HTMLResponse(
        f'<div class="p-3 rounded-lg bg-rose-50 dark:bg-rose-950/60 border border-rose-300 dark:border-rose-700 text-rose-800 dark:text-rose-200 text-sm">{res.detail}</div>'
    )


@router.post("")
async def settings_save(
    request: Request,
    csrf_token: Annotated[str, Form()],
    prewipe_group_id: Annotated[str, Form()],
    bios_mode: Annotated[str, Form()] = "intune_native",
    itil_provider: Annotated[str, Form()] = "generic",
    auto_ai_diagnose: Annotated[str | None, Form()] = None,
    dry_run_mode: Annotated[str | None, Form()] = None,
    auto_start_refurbish: Annotated[str | None, Form()] = None,
    auto_start_leasing: Annotated[str | None, Form()] = None,
    cmdb_status_field: Annotated[str, Form()] = "cmdb_status",
    cmdb_refurbish_statuses: Annotated[str, Form()] = "Return, Refurbish, Reinstall",
    cmdb_leasing_statuses: Annotated[str, Form()] = "Leasing Return, End of Lease",
    autopilot_group_tags: Annotated[str, Form()] = "",
    retention_days: Annotated[int, Form()] = 365,
    timezone: Annotated[str, Form()] = "system",
    datetime_format: Annotated[str, Form()] = "%d.%m.%Y %H:%M:%S",
    cmdb_writeback_enabled: Annotated[str | None, Form()] = None,
    cmdb_writeback_preset: Annotated[str, Form()] = "generic",
    cmdb_writeback_method: Annotated[str, Form()] = "PATCH",
    cmdb_writeback_url: Annotated[str, Form()] = "",
    cmdb_writeback_auth_type: Annotated[str, Form()] = "none",
    cmdb_writeback_auth_header: Annotated[str, Form()] = "X-API-Key",
    cmdb_writeback_secret: Annotated[str, Form()] = "",
    cmdb_writeback_status_refurbish: Annotated[str, Form()] = "Bereit",
    cmdb_writeback_status_leasing: Annotated[str, Form()] = "Leasing Return",
    cmdb_writeback_quick_statuses: Annotated[str, Form()] = "Bereit, Leasing Return, Returned, Repair",
    cmdb_writeback_payload_template: Annotated[str, Form()] = '{"status":"{{target_status}}","serial_number":"{{serial_number}}"}',
    notify_webhook_url: Annotated[str, Form()] = "",
    notify_lang: Annotated[str, Form()] = "de",
    notify_on_error: Annotated[str | None, Form()] = None,
    notify_on_success: Annotated[str | None, Form()] = None,
    admin_group_object_id: Annotated[str, Form()] = "",
    helpdesk_group_object_id: Annotated[str, Form()] = "",
    bios_admin_pw: Annotated[str, Form()] = "",
    openai_api_key: Annotated[str, Form()] = "",
    ai_provider: Annotated[str, Form()] = "openai",
    openai_model: Annotated[str, Form()] = "gpt-4o-mini",
    preferred_lang: Annotated[str, Form()] = "de",
    preferred_theme: Annotated[str, Form()] = "light",
    vendors: Annotated[list[str] | None, Form()] = None,
):
    session = require_admin_csrf(request, csrf_token)
    _require_admin_role(session)

    selected_vendors = [v for v in (vendors or []) if v in {"lenovo", "dell", "hp", "surface"}]
    if not selected_vendors:
        selected_vendors = ["lenovo", "dell", "hp", "surface"]

    refurb_list = [s.strip() for s in cmdb_refurbish_statuses.split(",") if s.strip()]
    leasing_list = [s.strip() for s in cmdb_leasing_statuses.split(",") if s.strip()]
    quick_list = [s.strip() for s in cmdb_writeback_quick_statuses.split(",") if s.strip()]
    tag_list = [s.strip() for s in autopilot_group_tags.split(",") if s.strip()]

    tz_clean = timezone if timezone in ALLOWED_TIMEZONES else "system"
    fmt_clean = datetime_format if datetime_format in ALLOWED_DATETIME_FORMAT_KEYS else "%d.%m.%Y %H:%M:%S"

    async with get_db() as db:
        await db.execute(
            """
            UPDATE integration_profiles
            SET itil_provider = ?, enabled_vendors = ?, bios_mode = ?,
                prewipe_group_id = ?, auto_ai_diagnose = ?,
                dry_run_mode = ?, auto_start_refurbish = ?, auto_start_leasing = ?,
                cmdb_status_field = ?, cmdb_refurbish_statuses = ?, cmdb_leasing_statuses = ?,
                autopilot_group_tags = ?, retention_days = ?, timezone = ?, datetime_format = ?,
                cmdb_writeback_enabled = ?, cmdb_writeback_preset = ?, cmdb_writeback_method = ?,
                cmdb_writeback_url = ?, cmdb_writeback_auth_type = ?, cmdb_writeback_auth_header = ?,
                cmdb_writeback_status_refurbish = ?, cmdb_writeback_status_leasing = ?,
                cmdb_writeback_quick_statuses = ?, cmdb_writeback_payload_template = ?,
                notify_webhook_url = ?, notify_lang = ?,
                notify_on_error = ?, notify_on_success = ?, updated_at = ?
            WHERE id = 1
            """,
            (
                itil_provider,
                json.dumps(selected_vendors),
                bios_mode if bios_mode in {"intune_native", "mtls_jit"} else "intune_native",
                prewipe_group_id.strip(),
                1 if auto_ai_diagnose else 0,
                1 if dry_run_mode else 0,
                1 if auto_start_refurbish else 0,
                1 if auto_start_leasing else 0,
                cmdb_status_field.strip() or "cmdb_status",
                json.dumps(refurb_list),
                json.dumps(leasing_list),
                json.dumps(tag_list),
                clamp_retention_days(retention_days),
                tz_clean,
                fmt_clean,
                1 if cmdb_writeback_enabled else 0,
                cmdb_writeback_preset if cmdb_writeback_preset in CMDB_WRITEBACK_PRESETS else "generic",
                cmdb_writeback_method if cmdb_writeback_method in {"PATCH", "PUT", "POST"} else "PATCH",
                cmdb_writeback_url.strip(),
                cmdb_writeback_auth_type if cmdb_writeback_auth_type in {"none", "bearer", "api_key_header", "basic"} else "none",
                cmdb_writeback_auth_header.strip() or "X-API-Key",
                cmdb_writeback_status_refurbish.strip(),
                cmdb_writeback_status_leasing.strip(),
                json.dumps(quick_list),
                cmdb_writeback_payload_template.strip() or '{"status":"{{target_status}}","serial_number":"{{serial_number}}"}',
                notify_webhook_url.strip(),
                notify_lang if notify_lang in ("de", "en") else "de",
                1 if notify_on_error else 0,
                1 if notify_on_success else 0,
                utc_now_iso(),
            ),
        )
        await db.commit()

    set_active_datetime_config(tz_clean, fmt_clean)

    await set_secret_config("admin_group_object_id", admin_group_object_id.strip())
    await set_secret_config("helpdesk_group_object_id", helpdesk_group_object_id.strip())
    await set_secret_config("ai_provider", ai_provider)
    await set_secret_config("openai_model", openai_model.strip() or "gpt-4o-mini")
    if cmdb_writeback_secret.strip():
        await set_secret_config("cmdb_writeback_secret", cmdb_writeback_secret.strip())
    if bios_admin_pw.strip():
        await set_secret_config("bios_admin_pw", bios_admin_pw.strip())
    if openai_api_key.strip():
        await set_secret_config("openai_api_key", openai_api_key.strip())

    chosen_lang = preferred_lang if preferred_lang in ("de", "en") else "de"
    chosen_theme = preferred_theme if preferred_theme in ("light", "dark", "system") else "light"
    await upsert_user_prefs(
        str(session.get("user", "Admin")),
        str(session.get("role", "admin")),
        lang=chosen_lang,
        theme=chosen_theme,
    )

    resp = RedirectResponse(url="/settings?saved=1", status_code=status.HTTP_303_SEE_OTHER)
    secure_cookie = get_settings().app_base_url.startswith("https://")
    resp.set_cookie(key="ui_lang", value=chosen_lang, max_age=31536000, samesite="lax", secure=secure_cookie)
    resp.set_cookie(key="ui_theme", value=chosen_theme, max_age=31536000, samesite="lax", secure=secure_cookie)
    return resp


@router.post("/run-retention", response_class=HTMLResponse)
async def settings_run_retention(request: Request, csrf_token: Annotated[str, Form()]):
    session = require_admin_csrf(request, csrf_token)
    _require_admin_role(session)
    prefs = await get_user_prefs(str(session.get("user", "")))
    lang = get_request_lang(request, prefs["preferred_lang"])
    result = await cleanup_expired_records()
    msg = t(
        "settings.retention.ran",
        lang,
        jobs=result["deleted_jobs"],
        devices=result["deleted_devices"],
        logs=result["deleted_logs"],
    )
    return HTMLResponse(
        f'<div class="p-3 rounded-lg bg-emerald-50 dark:bg-emerald-950/60 border border-emerald-300 dark:border-emerald-700 text-emerald-800 dark:text-emerald-200 text-sm">{msg}</div>'
    )


@router.post("/demo-data/seed")
async def settings_demo_seed(request: Request, csrf_token: Annotated[str, Form()]):
    session = require_admin_csrf(request, csrf_token)
    _require_admin_role(session)
    res = await seed_demo_data(count=1000)
    return RedirectResponse(
        url=f"/settings?demo_seeded=1&demo_n={res['devices']}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/demo-data/clean")
async def settings_demo_clean(request: Request, csrf_token: Annotated[str, Form()]):
    session = require_admin_csrf(request, csrf_token)
    _require_admin_role(session)
    res = await clean_demo_data()
    return RedirectResponse(
        url=f"/settings?demo_cleaned=1&demo_n={res['deleted_devices']}",
        status_code=status.HTTP_303_SEE_OTHER,
    )
