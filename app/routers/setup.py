import json
import secrets
from typing import Annotated

import httpx
from fastapi import APIRouter, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import get_settings
from app.core.graph_client import graph_client
from app.core.itil_presets import ITIL_PRESETS, get_preset_json
from app.database import get_db, get_integration_profile, is_setup_completed, utc_now_iso
from app.i18n import get_request_lang, t
from app.security import (
    get_secret_config,
    set_secret_config,
    sha256_hex,
    sign_session_cookie,
    verify_bootstrap_token,
    verify_session_cookie,
)
from app.templating import templates

router = APIRouter(prefix="/setup", tags=["setup"])

SETUP_COOKIE_NAME = "autopilot_setup_session"


def _has_valid_setup_session(request: Request) -> bool:
    cookie = request.cookies.get(SETUP_COOKIE_NAME, "")
    data = verify_session_cookie(cookie, max_age_seconds=7200)
    return bool(data and data.get("setup_authorized") is True)


@router.get("/auth", response_class=HTMLResponse)
async def setup_auth_page(request: Request):
    if await is_setup_completed():
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    lang = get_request_lang(request)
    return templates.TemplateResponse(
        request,
        "setup/auth.html",
        {"error": None, "lang": lang},
    )


@router.post("/auth", response_class=HTMLResponse)
async def setup_auth_submit(request: Request, bootstrap_token: Annotated[str, Form()]):
    if await is_setup_completed():
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    lang = get_request_lang(request)
    if not verify_bootstrap_token(bootstrap_token):
        return templates.TemplateResponse(
            request,
            "setup/auth.html",
            {"error": t("setup.auth.invalid", lang), "lang": lang},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    resp = RedirectResponse(url="/setup", status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(
        key=SETUP_COOKIE_NAME,
        value=sign_session_cookie({"setup_authorized": True}),
        httponly=True,
        samesite="lax",
        secure=get_settings().app_base_url.startswith("https://"),
    )
    return resp


@router.get("", response_class=HTMLResponse)
async def setup_wizard_page(request: Request, step: int = 1):
    if await is_setup_completed():
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    if not _has_valid_setup_session(request):
        return RedirectResponse(url="/setup/auth", status_code=status.HTTP_302_FOUND)

    profile = await get_integration_profile()
    settings = get_settings()
    step = max(1, min(4, step))
    lang = get_request_lang(request)
    context = {
        "lang": lang,
        "step": step,
        "profile": profile,
        "presets": ITIL_PRESETS,
        "app_base_url": settings.app_base_url.rstrip("/"),
        "tenant_id": await get_secret_config("azure_tenant_id"),
        "client_id": await get_secret_config("azure_client_id"),
        "prewipe_group_id": profile.get("prewipe_group_id", ""),
        "ai_provider": await get_secret_config("ai_provider") or "openai",
        "azure_openai_endpoint": await get_secret_config("azure_openai_endpoint"),
        "azure_openai_deployment": await get_secret_config("azure_openai_deployment"),
    }
    return templates.TemplateResponse(request, "setup/wizard.html", context)


@router.post("/step1/test-graph", response_class=HTMLResponse)
async def setup_step1_test_graph(
    request: Request,
    tenant_id: Annotated[str, Form()],
    client_id: Annotated[str, Form()],
    client_secret: Annotated[str, Form()],
):
    if not _has_valid_setup_session(request):
        return HTMLResponse("Setup-Session abgelaufen.", status_code=401)

    res = await graph_client.test_connection_and_permissions(tenant_id, client_id, client_secret)
    if res.ok:
        await set_secret_config("azure_tenant_id", tenant_id.strip())
        await set_secret_config("azure_client_id", client_id.strip())
        await set_secret_config("azure_client_secret", client_secret.strip())

    return templates.TemplateResponse(
        request,
        "setup/partials/graph_test_result.html",
        {"result": res},
    )


@router.post("/step2/preset", response_class=HTMLResponse)
async def setup_step2_preset(
    request: Request,
    itil_provider: Annotated[str, Form()],
):
    if not _has_valid_setup_session(request):
        return HTMLResponse("Setup-Session abgelaufen.", status_code=401)

    if itil_provider not in ITIL_PRESETS:
        itil_provider = "generic"

    raw_api_key = f"ztao_{secrets.token_urlsafe(32)}"
    key_hash = sha256_hex(raw_api_key)

    async with get_db() as db:
        await db.execute(
            """
            UPDATE integration_profiles
            SET itil_provider = ?, webhook_api_key_hash = ?, updated_at = ?
            WHERE id = 1
            """,
            (itil_provider, key_hash, utc_now_iso()),
        )
        await db.commit()

    base_url = get_settings().app_base_url.rstrip("/")
    webhook_url = f"{base_url}/api/v1/webhooks/itsm/{itil_provider}"
    return templates.TemplateResponse(
        request,
        "setup/partials/itil_snippet.html",
        {
            "preset": ITIL_PRESETS[itil_provider],
            "webhook_url": webhook_url,
            "api_key": raw_api_key,
            "payload_json": get_preset_json(itil_provider),
        },
    )


@router.post("/step3/hardware", response_class=HTMLResponse)
async def setup_step3_hardware(
    request: Request,
    prewipe_group_id: Annotated[str, Form()],
    bios_mode: Annotated[str, Form()] = "intune_native",
    bios_admin_pw: Annotated[str, Form()] = "",
    vendors: Annotated[list[str] | None, Form()] = None,
):
    if not _has_valid_setup_session(request):
        return HTMLResponse("Setup-Session abgelaufen.", status_code=401)

    selected_vendors = [v for v in (vendors or []) if v in {"lenovo", "dell", "hp", "surface"}]
    if not selected_vendors:
        selected_vendors = ["lenovo", "dell", "hp", "surface"]

    if bios_mode not in {"intune_native", "mtls_jit"}:
        bios_mode = "intune_native"

    async with get_db() as db:
        await db.execute(
            """
            UPDATE integration_profiles
            SET enabled_vendors = ?, bios_mode = ?, prewipe_group_id = ?, updated_at = ?
            WHERE id = 1
            """,
            (json.dumps(selected_vendors), bios_mode, prewipe_group_id.strip(), utc_now_iso()),
        )
        await db.commit()

    if bios_admin_pw.strip():
        await set_secret_config("bios_admin_pw", bios_admin_pw.strip())

    return HTMLResponse(
        '<div class="p-3 rounded-lg bg-emerald-950/60 border border-emerald-700 text-emerald-200 text-sm">'
        f"Hardware-Profil gespeichert ({', '.join(selected_vendors)} | Modus: {bios_mode}). "
        '<a href="/setup?step=4" class="underline font-semibold ml-2">Weiter zu Schritt 4 &rarr;</a>'
        "</div>"
    )


@router.post("/step4/test-ai", response_class=HTMLResponse)
async def setup_step4_test_ai(
    request: Request,
    ai_provider: Annotated[str, Form()] = "openai",
    openai_api_key: Annotated[str, Form()] = "",
    openai_model: Annotated[str, Form()] = "gpt-4o-mini",
    azure_openai_endpoint: Annotated[str, Form()] = "",
    azure_openai_deployment: Annotated[str, Form()] = "",
):
    if not _has_valid_setup_session(request):
        return HTMLResponse("Setup-Session abgelaufen.", status_code=401)

    if not openai_api_key.strip():
        return HTMLResponse(
            '<div class="p-3 rounded-lg bg-amber-950/60 border border-amber-700 text-amber-200 text-sm">'
            "Kein API-Key angegeben – KI-Fehleranalyse bleibt optional deaktiviert.</div>"
        )

    ok = False
    detail = ""
    try:
        async with httpx.AsyncClient(trust_env=True, timeout=15.0) as client:
            if ai_provider == "azure_openai":
                url = (
                    f"{azure_openai_endpoint.rstrip('/')}/openai/deployments/"
                    f"{azure_openai_deployment.strip()}/chat/completions?api-version=2024-08-01-preview"
                )
                resp = await client.post(
                    url,
                    headers={"api-key": openai_api_key.strip()},
                    json={"messages": [{"role": "user", "content": "ping"}], "max_tokens": 5},
                )
            else:
                resp = await client.get(
                    "https://api.openai.com/v1/models",
                    headers={"Authorization": f"Bearer {openai_api_key.strip()}"},
                )
            if resp.status_code == 200:
                ok = True
                detail = "KI-Verbindung erfolgreich getestet und verschlüsselt gespeichert."
            else:
                detail = f"API-Fehler (HTTP {resp.status_code}): {resp.text[:250]}"
    except httpx.HTTPError as exc:
        detail = f"Netzwerk-/TLS-Fehler beim KI-Test: {exc}"

    if ok:
        await set_secret_config("ai_provider", ai_provider)
        await set_secret_config("openai_api_key", openai_api_key.strip())
        await set_secret_config("openai_model", openai_model.strip() or "gpt-4o-mini")
        await set_secret_config("azure_openai_endpoint", azure_openai_endpoint.strip())
        await set_secret_config("azure_openai_deployment", azure_openai_deployment.strip())
        return HTMLResponse(
            f'<div class="p-3 rounded-lg bg-emerald-950/60 border border-emerald-700 text-emerald-200 text-sm">{detail}</div>'
        )
    return HTMLResponse(
        f'<div class="p-3 rounded-lg bg-rose-950/60 border border-rose-700 text-rose-200 text-sm">{detail}</div>'
    )


@router.post("/complete")
async def setup_complete(request: Request):
    if not _has_valid_setup_session(request):
        return RedirectResponse(url="/setup/auth", status_code=status.HTTP_302_FOUND)

    async with get_db() as db:
        await db.execute(
            "UPDATE integration_profiles SET setup_completed = 1, updated_at = ? WHERE id = 1",
            (utc_now_iso(),),
        )
        await db.commit()

    resp = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    resp.delete_cookie(SETUP_COOKIE_NAME)
    resp.set_cookie(
        key="autopilot_admin_session",
        value=sign_session_cookie({"user": "Setup-Admin", "role": "admin", "csrf_token": secrets.token_urlsafe(24)}),
        httponly=True,
        samesite="lax",
        secure=get_settings().app_base_url.startswith("https://"),
    )
    return resp
