import asyncio
import csv
import io
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from app.config import get_settings
from app.core.ai_analyzer import ai_analyzer
from app.core.cmdb_writeback import send_cmdb_writeback, trigger_auto_writeback_for_job
from app.core.datetime_utils import format_dt, now_local_dt
from app.core.graph_client import graph_client
from app.core.log_buffer import ring_log_handler
from app.core.state_machine import state_machine
from app.database import (
    get_db,
    get_integration_profile,
    get_user_prefs,
    insert_audit_log,
    record_state_transition,
    upsert_user_lang,
    upsert_user_prefs,
    utc_now_iso,
)
from app.i18n import SUPPORTED_LANGS, get_request_lang, t
from app.security import (
    constant_time_compare,
    get_secret_config,
    sha256_hex,
    sign_session_cookie,
    verify_session_cookie,
)
from app.templating import templates

router = APIRouter(tags=["ui"])

ADMIN_COOKIE_NAME = "autopilot_admin_session"
OIDC_STATE_COOKIE = "autopilot_oidc_state"

ACTIVE_STATES = (
    "PENDING_APPROVAL",
    "QUEUED",
    "PREFLIGHT_RUNNING",
    "BIOS_RESET_PENDING",
    "WIPE_TRIGGERED",
    "WIPING",
    "CLEANUP_CLOUD",
)

ALL_CSV_COLUMNS = [
    ("serial", "csv.serial"),
    ("model", "csv.model"),
    ("workflow", "csv.workflow"),
    ("group_tag", "csv.group_tag"),
    ("rental_slip", "csv.rental_slip"),
    ("lease_end", "csv.lease_end"),
    ("ticket", "csv.ticket"),
    ("status", "csv.status"),
    ("bios_reset", "csv.bios_reset"),
    ("remote_wipe", "csv.remote_wipe"),
    ("intune_del", "csv.intune_del"),
    ("autopilot_del", "csv.autopilot_del"),
    ("entra_del", "csv.entra_del"),
    ("triggered_by", "csv.triggered_by"),
    ("completed_at", "csv.completed_at"),
    ("dry_run", "csv.dry_run"),
]


def get_admin_session(request: Request) -> dict | None:
    cookie = request.cookies.get(ADMIN_COOKIE_NAME, "")
    return verify_session_cookie(cookie, max_age_seconds=28800)


async def _resolve_user_ui(request: Request, session: dict | None = None) -> tuple[str, str]:
    user_lang = None
    user_theme = None
    if session and session.get("user"):
        prefs = await get_user_prefs(str(session["user"]))
        user_lang = prefs["preferred_lang"]
        user_theme = prefs["preferred_theme"]
    lang = get_request_lang(request, user_lang)
    cookie_theme = request.cookies.get("ui_theme", "")
    theme = cookie_theme if cookie_theme in ("light", "dark", "system") else (user_theme or "light")
    return lang, theme


def require_admin_csrf(request: Request, csrf_token: str) -> dict:
    session = get_admin_session(request)
    if not session:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Anmeldung erforderlich.")
    if session.get("role", "admin") not in ("admin", "helpdesk"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Keine Berechtigung.")
    expected_csrf = str(session.get("csrf_token") or "")
    if not csrf_token or not expected_csrf or not constant_time_compare(csrf_token, expected_csrf):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Ungültiger CSRF-Token.")
    return session


@router.get("/lang/{code}")
async def switch_language(request: Request, code: str, next: str = "/"):
    chosen = code.lower() if code.lower() in SUPPORTED_LANGS else "de"
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
    session = get_admin_session(request)
    if session and session.get("user"):
        await upsert_user_lang(str(session["user"]), str(session.get("role", "helpdesk")), chosen)

    resp = RedirectResponse(url=safe_next, status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(
        key="ui_lang",
        value=chosen,
        max_age=31536000,
        samesite="lax",
        secure=get_settings().app_base_url.startswith("https://"),
    )
    return resp


@router.post("/preferences/language")
async def set_language_preference(
    request: Request,
    lang: Annotated[str, Form()],
    next: Annotated[str, Form()] = "/",
):
    chosen = lang.lower() if lang.lower() in SUPPORTED_LANGS else "de"
    session = get_admin_session(request)
    if session and session.get("user"):
        await upsert_user_lang(str(session["user"]), str(session.get("role", "helpdesk")), chosen)

    secure_cookie = get_settings().app_base_url.startswith("https://")
    if "application/json" in request.headers.get("accept", "").lower():
        resp = JSONResponse({"ok": True, "lang": chosen})
        resp.set_cookie(key="ui_lang", value=chosen, max_age=31536000, samesite="lax", secure=secure_cookie)
        return resp

    safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
    resp = RedirectResponse(url=safe_next, status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(key="ui_lang", value=chosen, max_age=31536000, samesite="lax", secure=secure_cookie)
    return resp


@router.post("/preferences/theme")
async def switch_theme(
    request: Request,
    theme: Annotated[str, Form()],
    next: Annotated[str, Form()] = "/",
):
    chosen = theme if theme in ("light", "dark", "system") else "light"
    session = get_admin_session(request)
    if session and session.get("user"):
        await upsert_user_prefs(str(session["user"]), str(session.get("role", "helpdesk")), theme=chosen)

    secure_cookie = get_settings().app_base_url.startswith("https://")
    if "application/json" in request.headers.get("accept", "").lower():
        resp = JSONResponse({"ok": True, "theme": chosen})
        resp.set_cookie(key="ui_theme", value=chosen, max_age=31536000, samesite="lax", secure=secure_cookie)
        return resp

    safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
    resp = RedirectResponse(url=safe_next, status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(
        key="ui_theme",
        value=chosen,
        max_age=31536000,
        samesite="lax",
        secure=secure_cookie,
    )
    return resp


@router.post("/profile/password")
async def profile_password_save(
    request: Request,
    csrf_token: Annotated[str, Form()],
    new_password: Annotated[str, Form()],
):
    session = require_admin_csrf(request, csrf_token)
    if new_password.strip():
        await upsert_user_prefs(
            str(session["user"]),
            str(session.get("role", "helpdesk")),
            password_hash=sha256_hex(new_password.strip()),
        )
    return RedirectResponse(url="/profile?saved=1", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/profile", response_class=HTMLResponse)
async def profile_page(request: Request, saved: int = 0):
    session = get_admin_session(request)
    if not session:
        return RedirectResponse(url="/auth/login", status_code=status.HTTP_302_FOUND)

    lang, theme = await _resolve_user_ui(request, session)
    return templates.TemplateResponse(
        request,
        "profile.html",
        {
            "lang": lang,
            "theme": theme,
            "session": session,
            "saved": bool(saved),
        },
    )


@router.post("/profile")
async def profile_save(
    request: Request,
    csrf_token: Annotated[str, Form()],
    preferred_lang: Annotated[str, Form()] = "de",
    preferred_theme: Annotated[str, Form()] = "light",
    new_password: Annotated[str, Form()] = "",
):
    session = require_admin_csrf(request, csrf_token)
    chosen_lang = preferred_lang if preferred_lang in ("de", "en") else "de"
    chosen_theme = preferred_theme if preferred_theme in ("light", "dark", "system") else "light"
    pw_hash = sha256_hex(new_password.strip()) if new_password.strip() else None

    await upsert_user_prefs(
        str(session["user"]),
        str(session.get("role", "helpdesk")),
        lang=chosen_lang,
        theme=chosen_theme,
        password_hash=pw_hash,
    )

    resp = RedirectResponse(url="/profile?saved=1", status_code=status.HTTP_303_SEE_OTHER)
    secure_cookie = get_settings().app_base_url.startswith("https://")
    resp.set_cookie(key="ui_lang", value=chosen_lang, max_age=31536000, samesite="lax", secure=secure_cookie)
    resp.set_cookie(key="ui_theme", value=chosen_theme, max_age=31536000, samesite="lax", secure=secure_cookie)
    return resp


@router.get("/auth/login", response_class=HTMLResponse)
async def auth_login():
    tenant_id = await get_secret_config("azure_tenant_id")
    client_id = await get_secret_config("azure_client_id")
    if not tenant_id or not client_id:
        return RedirectResponse(url="/setup", status_code=status.HTTP_302_FOUND)

    state = secrets.token_urlsafe(24)
    redirect_uri = f"{get_settings().app_base_url.rstrip('/')}/auth/callback"
    params = urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "response_mode": "query",
            "scope": "openid profile email",
            "state": state,
        }
    )
    resp = RedirectResponse(
        url=f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/authorize?{params}",
        status_code=status.HTTP_302_FOUND,
    )
    resp.set_cookie(
        key=OIDC_STATE_COOKIE,
        value=sign_session_cookie({"state": state}),
        httponly=True,
        samesite="lax",
        secure=get_settings().app_base_url.startswith("https://"),
    )
    return resp


@router.get("/auth/callback")
async def auth_callback(request: Request, code: str = "", state: str = ""):
    state_cookie = verify_session_cookie(request.cookies.get(OIDC_STATE_COOKIE, ""), max_age_seconds=600)
    if not state_cookie or not code or not constant_time_compare(state, str(state_cookie.get("state", ""))):
        raise HTTPException(status_code=401, detail="Ungültiger OIDC-State.")

    tenant_id = await get_secret_config("azure_tenant_id")
    client_id = await get_secret_config("azure_client_id")
    client_secret = await get_secret_config("azure_client_secret")
    redirect_uri = f"{get_settings().app_base_url.rstrip('/')}/auth/callback"

    async with httpx.AsyncClient(trust_env=True, timeout=20.0) as client:
        token_resp = await client.post(
            f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token",
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if token_resp.status_code != 200:
            raise HTTPException(status_code=401, detail="Entra ID OIDC Token-Austausch fehlgeschlagen.")
        id_token = token_resp.json().get("id_token", "")
        claims = jwt.decode(id_token, options={"verify_signature": False})

    user_name = claims.get("preferred_username") or claims.get("name") or "IT-Admin"
    admin_group = await get_secret_config("admin_group_object_id")
    helpdesk_group = await get_secret_config("helpdesk_group_object_id")
    groups = claims.get("groups") or []

    role = "admin"
    if admin_group or helpdesk_group:
        if admin_group and admin_group in groups:
            role = "admin"
        elif helpdesk_group and helpdesk_group in groups:
            role = "helpdesk"
        else:
            raise HTTPException(status_code=403, detail="Benutzer ist weder in Admin- noch in Helpdesk-Gruppe.")

    csrf_token = secrets.token_urlsafe(24)
    resp = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    resp.delete_cookie(OIDC_STATE_COOKIE)
    resp.set_cookie(
        key=ADMIN_COOKIE_NAME,
        value=sign_session_cookie({"user": user_name, "role": role, "csrf_token": csrf_token}),
        httponly=True,
        samesite="lax",
        secure=get_settings().app_base_url.startswith("https://"),
    )
    return resp


@router.get("/auth/logout")
async def auth_logout():
    resp = RedirectResponse(url="/auth/login", status_code=status.HTTP_302_FOUND)
    resp.delete_cookie(ADMIN_COOKIE_NAME)
    return resp


SORT_COLUMNS = {
    "serial_number": "d.serial_number",
    "manufacturer": "COALESCE(d.manufacturer, '') || ' ' || COALESCE(d.model, '')",
    "workflow_type": "d.workflow_type",
    "target_group_tag": "COALESCE(d.target_group_tag, '')",
    "ticket_ref": "COALESCE(latest_ticket, '')",
    "triggered_by": "COALESCE(latest_triggered_by, '')",
    "current_state": "d.current_state",
    "updated_at": "d.updated_at",
}


def _build_dashboard_query(
    window: str,
    state: str,
    search: str,
    sort_by: str = "updated_at",
    sort_dir: str = "desc",
) -> tuple[str, list[str]]:
    placeholders = ",".join("?" for _ in ACTIVE_STATES)
    query = """
        SELECT d.*,
               (SELECT j.ticket_ref FROM orchestration_jobs j WHERE j.device_id = d.id ORDER BY j.created_at DESC LIMIT 1) AS latest_ticket,
               (SELECT j.triggered_by FROM orchestration_jobs j WHERE j.device_id = d.id ORDER BY j.created_at DESC LIMIT 1) AS latest_triggered_by,
               (SELECT j.state_entered_at FROM orchestration_jobs j WHERE j.device_id = d.id ORDER BY j.created_at DESC LIMIT 1) AS state_entered_at
        FROM devices d
        WHERE 1=1
    """
    params: list[str] = []

    if window == "active":
        query += f" AND d.current_state IN ({placeholders})"
        params.extend(ACTIVE_STATES)
    elif window == "24h":
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        query += f" AND (d.current_state IN ({placeholders}) OR d.updated_at >= ?)"
        params.extend(ACTIVE_STATES)
        params.append(cutoff)
    elif window == "7d":
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        query += f" AND (d.current_state IN ({placeholders}) OR d.updated_at >= ?)"
        params.extend(ACTIVE_STATES)
        params.append(cutoff)
    elif window == "30d":
        cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        query += f" AND (d.current_state IN ({placeholders}) OR d.updated_at >= ?)"
        params.extend(ACTIVE_STATES)
        params.append(cutoff)
    elif window == "older":
        cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        query += f" AND d.current_state NOT IN ({placeholders}) AND d.updated_at < ?"
        params.extend(ACTIVE_STATES)
        params.append(cutoff)

    if state.strip():
        query += " AND d.current_state = ?"
        params.append(state.strip())

    q_clean = search.strip()
    if q_clean:
        like_val = f"%{q_clean}%"
        query += """
            AND (
                d.serial_number LIKE ?
                OR COALESCE(d.manufacturer, '') LIKE ?
                OR COALESCE(d.model, '') LIKE ?
                OR COALESCE(d.rental_slip_number, '') LIKE ?
                OR COALESCE(d.target_group_tag, '') LIKE ?
                OR d.current_state LIKE ?
                OR EXISTS (
                    SELECT 1 FROM orchestration_jobs j2
                    WHERE j2.device_id = d.id AND (
                        COALESCE(j2.triggered_by, '') LIKE ?
                        OR COALESCE(j2.ticket_ref, '') LIKE ?
                        OR COALESCE(j2.target_group_tag, '') LIKE ?
                    )
                )
            )
        """
        params.extend([like_val] * 9)

    col_expr = SORT_COLUMNS.get(sort_by, "d.updated_at")
    direction = "ASC" if sort_dir.lower() == "asc" else "DESC"
    query += f" ORDER BY {col_expr} {direction}, d.updated_at DESC LIMIT 100"
    return query, params


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    state: str = "",
    q: str = "",
    serial: str = "",
    window: str = "24h",
    sort_by: str = "updated_at",
    sort_dir: str = "desc",
):
    session = get_admin_session(request)
    if not session:
        return RedirectResponse(url="/auth/login", status_code=status.HTTP_302_FOUND)

    lang, theme = await _resolve_user_ui(request, session)
    win = window if window in ("active", "24h", "7d", "30d", "older") else "24h"
    s_by = sort_by if sort_by in SORT_COLUMNS else "updated_at"
    s_dir = "asc" if sort_dir.lower() == "asc" else "desc"
    search_val = (q or serial).strip()
    query, params = _build_dashboard_query(win, state, search_val, s_by, s_dir)

    async with get_db() as db:
        async with db.execute(query, params) as cur:
            devices = [dict(r) for r in await cur.fetchall()]
        async with db.execute("SELECT current_state, COUNT(*) AS cnt FROM devices GROUP BY current_state") as cur:
            counts = {r["current_state"]: r["cnt"] for r in await cur.fetchall()}

    profile = await get_integration_profile()
    predefined_group_tags = [str(x).strip() for x in (profile.get("autopilot_group_tags") or []) if str(x).strip()]
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "lang": lang,
            "theme": theme,
            "session": session,
            "devices": devices,
            "counts": counts,
            "profile": profile,
            "predefined_group_tags": predefined_group_tags,
            "filter_state": state.strip(),
            "search_q": search_val,
            "window": win,
            "sort_by": s_by,
            "sort_dir": s_dir,
            "csv_columns": ALL_CSV_COLUMNS,
        },
    )


@router.get("/partials/devices-table", response_class=HTMLResponse)
async def devices_table_partial(
    request: Request,
    state: str = "",
    q: str = "",
    serial: str = "",
    window: str = "24h",
    sort_by: str = "updated_at",
    sort_dir: str = "desc",
):
    session = get_admin_session(request)
    if not session:
        return HTMLResponse("Session abgelaufen", status_code=401)
    lang, theme = await _resolve_user_ui(request, session)
    win = window if window in ("active", "24h", "7d", "30d", "older") else "24h"
    s_by = sort_by if sort_by in SORT_COLUMNS else "updated_at"
    s_dir = "asc" if sort_dir.lower() == "asc" else "desc"
    search_val = (q or serial).strip()
    query, params = _build_dashboard_query(win, state, search_val, s_by, s_dir)
    async with get_db() as db:
        async with db.execute(query, params) as cur:
            devices = [dict(r) for r in await cur.fetchall()]
    return templates.TemplateResponse(
        request,
        "partials/devices_table.html",
        {
            "devices": devices,
            "lang": lang,
            "theme": theme,
            "session": session,
            "window": win,
            "filter_state": state.strip(),
            "search_q": search_val,
            "sort_by": s_by,
            "sort_dir": s_dir,
        },
    )


@router.get("/archive", response_class=HTMLResponse)
async def archive_page(
    request: Request,
    q: str = "",
    from_date: str = "",
    to_date: str = "",
    workflow_type: str = "",
    state: str = "",
    serial: str = "",
    ticket_ref: str = "",
    rental_slip_number: str = "",
    page: int = 1,
):
    session = get_admin_session(request)
    if not session:
        return RedirectResponse(url="/auth/login", status_code=status.HTTP_302_FOUND)

    lang, theme = await _resolve_user_ui(request, session)
    page = max(1, page)
    per_page = 25
    offset = (page - 1) * per_page

    where = "WHERE 1=1"
    params: list[str | int] = []
    if q.strip():
        like_q = f"%{q.strip()}%"
        where += """
            AND (
                d.serial_number LIKE ?
                OR COALESCE(d.manufacturer, '') LIKE ?
                OR COALESCE(d.model, '') LIKE ?
                OR COALESCE(d.rental_slip_number, '') LIKE ?
                OR COALESCE(d.target_group_tag, '') LIKE ?
                OR d.current_state LIKE ?
                OR d.workflow_type LIKE ?
                OR EXISTS (
                    SELECT 1 FROM orchestration_jobs j2
                    WHERE j2.device_id = d.id AND (
                        COALESCE(j2.triggered_by, '') LIKE ?
                        OR COALESCE(j2.ticket_ref, '') LIKE ?
                    )
                )
            )
        """
        params.extend([like_q] * 9)
    if from_date.strip():
        where += " AND d.updated_at >= ?"
        params.append(from_date.strip())
    if to_date.strip():
        where += " AND d.updated_at <= ?"
        params.append(to_date.strip() + "T23:59:59")
    if workflow_type.strip():
        where += " AND d.workflow_type = ?"
        params.append(workflow_type.strip())
    if state.strip():
        where += " AND d.current_state = ?"
        params.append(state.strip())
    if serial.strip():
        where += " AND d.serial_number LIKE ?"
        params.append(f"%{serial.strip().upper()}%")
    if rental_slip_number.strip():
        where += " AND d.rental_slip_number LIKE ?"
        params.append(f"%{rental_slip_number.strip()}%")
    if ticket_ref.strip():
        where += " AND EXISTS (SELECT 1 FROM orchestration_jobs j2 WHERE j2.device_id = d.id AND j2.ticket_ref LIKE ?)"
        params.append(f"%{ticket_ref.strip()}%")

    sql = f"""
        SELECT d.*,
               (SELECT j.ticket_ref FROM orchestration_jobs j WHERE j.device_id = d.id ORDER BY j.created_at DESC LIMIT 1) AS latest_ticket
        FROM devices d
        {where}
        ORDER BY d.updated_at DESC
        LIMIT ? OFFSET ?
    """
    async with get_db() as db:
        async with db.execute(sql, [*params, per_page + 1, offset]) as cur:
            rows = [dict(r) for r in await cur.fetchall()]

    has_next = len(rows) > per_page
    devices = rows[:per_page]
    profile = await get_integration_profile()
    return templates.TemplateResponse(
        request,
        "archive.html",
        {
            "lang": lang,
            "theme": theme,
            "session": session,
            "devices": devices,
            "retention_days": profile.get("retention_days", 365),
            "page": page,
            "has_next": has_next,
            "q": q,
            "from_date": from_date,
            "to_date": to_date,
            "workflow_type": workflow_type,
            "state": state,
            "serial": serial,
            "ticket_ref": ticket_ref,
            "rental_slip_number": rental_slip_number,
            "csv_columns": ALL_CSV_COLUMNS,
        },
    )


LEASING_SORT_COLUMNS = {
    "serial_number": "d.serial_number",
    "rental_slip_number": "COALESCE(d.rental_slip_number, '')",
    "lease_end_date": "COALESCE(d.lease_end_date, '9999-12-31')",
    "ticket_ref": "COALESCE(latest_ticket, '')",
    "triggered_by": "COALESCE(latest_triggered_by, '')",
    "current_state": "d.current_state",
    "updated_at": "d.updated_at",
}


@router.get("/leasing", response_class=HTMLResponse)
async def leasing_page(
    request: Request,
    q: str = "",
    sort_by: str = "lease_end_date",
    sort_dir: str = "asc",
):
    session = get_admin_session(request)
    if not session:
        return RedirectResponse(url="/auth/login", status_code=status.HTTP_302_FOUND)

    lang, theme = await _resolve_user_ui(request, session)
    s_by = sort_by if sort_by in LEASING_SORT_COLUMNS else "lease_end_date"
    s_dir = "desc" if sort_dir.lower() == "desc" else "asc"
    col_expr = LEASING_SORT_COLUMNS[s_by]

    where = "WHERE d.workflow_type = 'leasing_return'"
    params: list[str] = []
    if q.strip():
        like_q = f"%{q.strip()}%"
        where += """
            AND (
                d.serial_number LIKE ?
                OR COALESCE(d.rental_slip_number, '') LIKE ?
                OR d.current_state LIKE ?
                OR EXISTS (
                    SELECT 1 FROM orchestration_jobs j2
                    WHERE j2.device_id = d.id AND (
                        COALESCE(j2.ticket_ref, '') LIKE ?
                        OR COALESCE(j2.triggered_by, '') LIKE ?
                    )
                )
            )
        """
        params.extend([like_q] * 5)

    async with get_db() as db:
        async with db.execute(
            f"""
            SELECT d.*,
                   (SELECT j.ticket_ref FROM orchestration_jobs j WHERE j.device_id = d.id ORDER BY j.created_at DESC LIMIT 1) AS latest_ticket,
                   (SELECT j.triggered_by FROM orchestration_jobs j WHERE j.device_id = d.id ORDER BY j.created_at DESC LIMIT 1) AS latest_triggered_by,
                   (SELECT j.state_entered_at FROM orchestration_jobs j WHERE j.device_id = d.id ORDER BY j.created_at DESC LIMIT 1) AS state_entered_at
            FROM devices d
            {where}
            ORDER BY {col_expr} {s_dir.upper()}, d.updated_at DESC
            LIMIT 200
            """,
            params,
        ) as cur:
            devices = [dict(r) for r in await cur.fetchall()]

    profile = await get_integration_profile()
    return templates.TemplateResponse(
        request,
        "leasing.html",
        {
            "lang": lang,
            "theme": theme,
            "session": session,
            "devices": devices,
            "q": q,
            "sort_by": s_by,
            "sort_dir": s_dir,
            "profile": profile,
        },
    )


@router.get("/leasing/print", response_class=HTMLResponse)
async def leasing_print_protocol(
    request: Request,
    rental_slip_number: str = "",
    from_date: str = "",
    to_date: str = "",
):
    session = get_admin_session(request)
    if not session:
        return RedirectResponse(url="/auth/login", status_code=status.HTTP_302_FOUND)

    lang, theme = await _resolve_user_ui(request, session)
    where = "WHERE d.workflow_type = 'leasing_return'"
    params: list[str] = []
    if rental_slip_number.strip():
        where += " AND d.rental_slip_number LIKE ?"
        params.append(f"%{rental_slip_number.strip()}%")
    if from_date.strip():
        where += " AND d.updated_at >= ?"
        params.append(from_date.strip())
    if to_date.strip():
        where += " AND d.updated_at <= ?"
        params.append(to_date.strip() + "T23:59:59")

    async with get_db() as db:
        async with db.execute(
            f"""
            SELECT d.*,
                   (SELECT j.ticket_ref FROM orchestration_jobs j WHERE j.device_id = d.id ORDER BY j.created_at DESC LIMIT 1) AS ticket_ref,
                   (SELECT j.is_dry_run FROM orchestration_jobs j WHERE j.device_id = d.id ORDER BY j.created_at DESC LIMIT 1) AS is_dry_run,
                   (SELECT COUNT(*) FROM audit_logs a WHERE a.device_id = d.id AND a.source = 'CLIENT_PS' AND a.exit_code = 0) AS bios_ok,
                   (SELECT COUNT(*) FROM audit_logs a WHERE a.device_id = d.id AND a.state_at_event = 'WIPING') AS wipe_ok
            FROM devices d
            {where}
            ORDER BY COALESCE(d.lease_end_date, '9999-12-31') ASC, d.serial_number ASC
            """,
            params,
        ) as cur:
            devices = [dict(r) for r in await cur.fetchall()]

    profile = await get_integration_profile()
    return templates.TemplateResponse(
        request,
        "leasing_print.html",
        {
            "lang": lang,
            "theme": theme,
            "session": session,
            "devices": devices,
            "rental_slip_number": rental_slip_number.strip() or "–",
            "protocol_date": format_dt(utc_now_iso(), tz_setting=profile.get("timezone"), fmt=profile.get("datetime_format")),
            "created_by": str(session.get("user", "Admin")),
        },
    )


async def _compute_health_payload() -> dict:
    profile = await get_integration_profile()

    # 1. SQLite WAL
    db_status, db_detail = "ok", "WAL aktiv"
    try:
        async with get_db() as db:
            await db.execute("SELECT 1")
            async with db.execute("PRAGMA journal_mode;") as cur:
                mode_row = await cur.fetchone()
                mode = str(mode_row[0]) if mode_row else "unknown"
            db_detail = f"Mode: {mode.upper()}"
    except Exception as exc:
        db_status, db_detail = "error", str(exc)

    # 2. Reconciliation-Loop
    rec_at = state_machine.last_reconcile_at
    if not rec_at:
        rec_status, rec_detail = "warn", "Initialisierung..."
    else:
        try:
            age_s = (datetime.now(timezone.utc) - datetime.fromisoformat(rec_at)).total_seconds()
            limit_s = get_settings().reconciliation_poll_seconds * 3
            rec_status = "ok" if age_s <= limit_s else "warn"
            rec_detail = f"Vor {int(age_s)}s"
        except ValueError:
            rec_status, rec_detail = "warn", rec_at

    # 3. Microsoft Graph API
    token, err_meta = await graph_client._get_cached_token()
    if token:
        graph_status, graph_detail = "ok", "Token & Verbindung OK"
    else:
        graph_status = "error" if (err_meta and err_meta.error_category != "INVALID_CREDENTIALS") else "warn"
        graph_detail = err_meta.error_category if err_meta else "Nicht konfiguriert"

    # 4. Teams-Benachrichtigungen
    webhook_url = str(profile.get("notify_webhook_url") or "").strip()
    notify_status = "ok" if webhook_url else "warn"
    notify_detail = "Aktiv / Konfiguriert" if webhook_url else "Deaktiviert"

    # 5. CMDB-Writeback
    wb_enabled = bool(profile.get("cmdb_writeback_enabled", False))
    wb_url = str(profile.get("cmdb_writeback_url") or "").strip()
    if wb_enabled and wb_url:
        wb_status, wb_detail = "ok", "Aktiv / Konfiguriert"
    elif wb_enabled:
        wb_status, wb_detail = "error", "URL fehlt"
    else:
        wb_status, wb_detail = "warn", "Deaktiviert"

    # 6. KI-Fehleranalyse
    ai_key = await get_secret_config("openai_api_key")
    ai_status = "ok" if ai_key else "warn"
    ai_detail = "Konfiguriert" if ai_key else "Deaktiviert"

    # 7. Betriebsmodus
    is_dry = bool(profile.get("dry_run_mode", False))
    mode_status = "warn" if is_dry else "ok"
    mode_detail = "DRY-RUN" if is_dry else "PRODUKTIV"

    return {
        "database": {"status": db_status, "detail": db_detail},
        "reconciliation": {"status": rec_status, "detail": rec_detail, "last_run": rec_at},
        "graph_api": {"status": graph_status, "detail": graph_detail},
        "notifications": {"status": notify_status, "detail": notify_detail},
        "cmdb_writeback": {"status": wb_status, "detail": wb_detail},
        "ai_diagnose": {"status": ai_status, "detail": ai_detail},
        "operating_mode": {"status": mode_status, "detail": mode_detail, "dry_run": is_dry},
    }


@router.get("/status", response_class=HTMLResponse)
async def status_page(request: Request):
    session = get_admin_session(request)
    if not session:
        return RedirectResponse(url="/auth/login", status_code=status.HTTP_302_FOUND)

    lang, theme = await _resolve_user_ui(request, session)
    health = await _compute_health_payload()

    async with get_db() as db:
        async with db.execute("SELECT current_state, COUNT(*) AS cnt FROM devices GROUP BY current_state") as cur:
            counts = {r["current_state"]: int(r["cnt"]) for r in await cur.fetchall()}
        async with db.execute("SELECT COALESCE(SUM(retry_count), 0) AS retries FROM orchestration_jobs") as cur:
            row = await cur.fetchone()
            total_retries = int(row["retries"]) if row else 0

    total_devices = sum(counts.values())
    success_count = (
        counts.get("AUTOPILOT_READY", 0)
        + counts.get("LEASING_RETURN_READY", 0)
        + counts.get("DRY_RUN_COMPLETE", 0)
    )
    failed_count = counts.get("FAILED", 0) + counts.get("AI_DIAGNOSED", 0)
    cancelled_count = counts.get("CANCELLED", 0)
    in_progress_count = sum(counts.get(s, 0) for s in ACTIVE_STATES)

    finished_total = success_count + failed_count + cancelled_count
    circ = 251.33
    if finished_total > 0:
        success_rate = round((success_count / finished_total) * 100, 1)
        s_len = round((success_count / finished_total) * circ, 2)
        f_len = round((failed_count / finished_total) * circ, 2)
        c_len = round((cancelled_count / finished_total) * circ, 2)
    else:
        success_rate = 100.0
        s_len, f_len, c_len = circ, 0.0, 0.0

    stats = {
        "total_devices": total_devices,
        "success_count": success_count,
        "failed_count": failed_count,
        "cancelled_count": cancelled_count,
        "in_progress_count": in_progress_count,
        "total_retries": total_retries,
        "success_rate": success_rate,
        "s_len": s_len,
        "f_len": f_len,
        "c_len": c_len,
        "f_offset": -s_len,
        "c_offset": -(s_len + f_len),
    }

    profile = await get_integration_profile()
    return templates.TemplateResponse(
        request,
        "status.html",
        {
            "lang": lang,
            "theme": theme,
            "session": session,
            "health": health,
            "stats": stats,
            "retention_days": profile.get("retention_days", 365),
        },
    )


@router.get("/partials/admin-logs", response_class=HTMLResponse)
async def admin_logs_partial(request: Request, level: str = "ALL"):
    session = get_admin_session(request)
    if not session:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Anmeldung erforderlich.")
    if session.get("role") != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Nur für Administratoren.")

    lang, _ = await _resolve_user_ui(request, session)
    await get_integration_profile()
    lvl = level.upper() if level.upper() in ("ALL", "WARNING", "ERROR") else "ALL"
    entries = ring_log_handler.get_entries(level=lvl)
    return templates.TemplateResponse(
        request,
        "partials/admin_logs.html",
        {"entries": entries, "lang": lang, "level": lvl},
    )


@router.get("/api/v1/health/details")
async def health_details(request: Request, compact: int = 0):
    session = get_admin_session(request)
    lang, _ = await _resolve_user_ui(request, session)
    payload = await _compute_health_payload()

    if "application/json" in request.headers.get("accept", "").lower():
        return JSONResponse(payload)
    if compact:
        issues = []
        overall = "ok"
        for key, item in payload.items():
            if item["status"] == "error":
                overall = "error"
                issues.append(f"{key}: {item['detail']}")
            elif item["status"] == "warn":
                if overall != "error":
                    overall = "warn"
                issues.append(f"{key}: {item['detail']}")
        return templates.TemplateResponse(
            request,
            "partials/health_badge.html",
            {"overall": overall, "issues": issues, "lang": lang},
        )
    return templates.TemplateResponse(request, "partials/health_bar.html", {"health": payload, "lang": lang})


async def _create_and_start_manual_job(
    *,
    serial: str,
    ticket_ref: str | None,
    workflow_type: str,
    rental_slip_number: str | None,
    lease_end_date: str | None,
    target_group_tag: str | None,
    is_dry_run: bool,
    triggered_by: str,
) -> tuple[bool, str, str]:
    now = utc_now_iso()
    job_id = str(uuid.uuid4())
    idem_key = f"manual-start-{serial}-{job_id}"

    async with get_db() as db:
        async with db.execute("SELECT id, current_state FROM devices WHERE serial_number = ?", (serial,)) as cur:
            dev = await cur.fetchone()
        if dev and dev["current_state"] in ACTIVE_STATES:
            return False, str(dev["id"]), f"Aktiver Job läuft bereits ({dev['current_state']})"

        if dev:
            device_id = str(dev["id"])
            await db.execute(
                """
                UPDATE devices SET
                    current_state = 'QUEUED', workflow_type = ?,
                    rental_slip_number = COALESCE(?, rental_slip_number),
                    lease_end_date = COALESCE(?, lease_end_date),
                    target_group_tag = COALESCE(?, target_group_tag),
                    updated_at = ?
                WHERE id = ?
                """,
                (workflow_type, rental_slip_number, lease_end_date, target_group_tag, now, device_id),
            )
        else:
            device_id = str(uuid.uuid4())
            await db.execute(
                """
                INSERT INTO devices (
                    id, serial_number, current_state, workflow_type,
                    rental_slip_number, lease_end_date, target_group_tag, updated_at
                ) VALUES (?, ?, 'QUEUED', ?, ?, ?, ?, ?)
                """,
                (device_id, serial, workflow_type, rental_slip_number, lease_end_date, target_group_tag, now),
            )

        await db.execute(
            """
            INSERT INTO orchestration_jobs (
                id, device_id, idempotency_key, ticket_ref, state, state_entered_at,
                is_dry_run, triggered_by, workflow_type, rental_slip_number, lease_end_date, target_group_tag, created_at
            ) VALUES (?, ?, ?, ?, 'QUEUED', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                device_id,
                idem_key,
                ticket_ref,
                now,
                1 if is_dry_run else 0,
                triggered_by,
                workflow_type,
                rental_slip_number,
                lease_end_date,
                target_group_tag,
                now,
            ),
        )
        await db.commit()

    await insert_audit_log(
        device_id=device_id,
        job_id=job_id,
        source="ORCHESTRATOR",
        severity="INFO",
        state_at_event="QUEUED",
        message=(
            f"Manuell gestartet ({workflow_type}) durch {triggered_by} "
            f"(Dry-Run={'Ja' if is_dry_run else 'Nein'}, Ticket={ticket_ref or '–'}, GroupTag={target_group_tag or '–'})"
        ),
    )
    asyncio.create_task(state_machine.start_job(job_id))
    return True, device_id, job_id


@router.post("/devices/start", response_class=HTMLResponse)
async def start_devices_modal(
    request: Request,
    csrf_token: Annotated[str, Form()],
    mode: Annotated[str, Form()] = "single",
    source_page: Annotated[str, Form()] = "dashboard",
    workflow_type: Annotated[str, Form()] = "autopilot_refurbish",
    serial_number: Annotated[str, Form()] = "",
    ticket_ref: Annotated[str, Form()] = "",
    target_group_tag: Annotated[str, Form()] = "",
    rental_slip_number: Annotated[str, Form()] = "",
    lease_end_date: Annotated[str, Form()] = "",
    bulk_text: Annotated[str, Form()] = "",
    is_dry_run: Annotated[str | None, Form()] = None,
    csv_file: UploadFile | None = File(default=None),
):
    session = require_admin_csrf(request, csrf_token)
    lang, _ = await _resolve_user_ui(request, session)
    triggered_by = str(session.get("user", "Admin"))
    dry_flag = bool(is_dry_run)
    profile = await get_integration_profile()
    allowed_tags = {str(x).strip() for x in (profile.get("autopilot_group_tags") or []) if str(x).strip()}

    # Strikte Trennung: Dashboard startet ausschließlich Refurbish; Leasing ausschließlich über /leasing
    if source_page != "leasing":
        wf = "autopilot_refurbish"
        rental_slip_number = ""
        lease_end_date = ""
    else:
        wf = "leasing_return"

    chosen_tag = target_group_tag.strip() or None
    if wf == "leasing_return":
        chosen_tag = None
    elif chosen_tag and chosen_tag not in allowed_tags:
        return HTMLResponse(
            f'<div class="p-3 rounded-lg bg-rose-50 dark:bg-rose-950/60 border border-rose-300 dark:border-rose-700 text-rose-800 dark:text-rose-200 text-sm">Ungültiges Group Tag: {chosen_tag}</div>',
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    entries: list[tuple[str, str | None, str | None, str | None, str | None]] = []
    skipped = 0

    if mode == "bulk":
        raw_lines: list[str] = []
        if csv_file and csv_file.filename:
            content_bytes = await csv_file.read()
            raw_lines.extend(content_bytes.decode("utf-8", errors="ignore").splitlines())
        if bulk_text.strip():
            raw_lines.extend(bulk_text.splitlines())

        seen: set[str] = set()
        for line in raw_lines:
            cleaned = line.strip()
            if not cleaned:
                continue
            parts = [p.strip() for p in cleaned.replace(",", ";").split(";")]
            ser = parts[0].upper()
            if ser in ("SERIAL", "SERIAL_NUMBER", "SERIENNUMMER"):
                continue
            if len(ser) < 3 or len(ser) > 64 or ser in seen:
                skipped += 1
                continue
            seen.add(ser)
            tref = parts[1] if len(parts) > 1 and parts[1] else None
            if wf == "autopilot_refurbish":
                gtag = (parts[2] if len(parts) > 2 and parts[2] else None) or chosen_tag
                if gtag and gtag not in allowed_tags:
                    return HTMLResponse(
                        f'<div class="p-3 rounded-lg bg-rose-50 dark:bg-rose-950/60 border border-rose-300 dark:border-rose-700 text-rose-800 dark:text-rose-200 text-sm">Ungültiges Group Tag im Bulk-Import: {gtag}</div>',
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )
                entries.append((ser, tref, None, None, gtag))
            else:
                rslip = parts[2] if len(parts) > 2 and parts[2] else (rental_slip_number.strip() or None)
                lend = parts[3][:10] if len(parts) > 3 and parts[3] else (lease_end_date.strip()[:10] or None)
                entries.append((ser, tref, rslip, lend, None))
    else:
        ser = serial_number.strip().upper()
        if len(ser) < 3 or len(ser) > 64:
            return HTMLResponse(
                '<div class="p-3 rounded-lg bg-rose-50 dark:bg-rose-950/60 border border-rose-300 dark:border-rose-700 text-rose-800 dark:text-rose-200 text-sm">Ungültige Seriennummer.</div>',
                status_code=400,
            )
        entries.append(
            (
                ser,
                ticket_ref.strip() or None,
                rental_slip_number.strip() or None,
                lease_end_date.strip()[:10] or None,
                chosen_tag,
            )
        )

    started = 0
    for ser, tref, rslip, lend, gtag in entries:
        ok, _, _ = await _create_and_start_manual_job(
            serial=ser,
            ticket_ref=tref,
            workflow_type=wf,
            rental_slip_number=rslip,
            lease_end_date=lend,
            target_group_tag=gtag,
            is_dry_run=dry_flag,
            triggered_by=triggered_by,
        )
        if ok:
            started += 1
        else:
            skipped += 1

    summary = t(
        "msg.started_summary",
        lang,
        started=started,
        skipped=skipped,
        dry_run=t("msg.yes", lang) if dry_flag else t("msg.no", lang),
    )
    resp = HTMLResponse(
        f'<div class="p-3 rounded-lg bg-emerald-50 dark:bg-emerald-950/60 border border-emerald-300 dark:border-emerald-700 text-emerald-800 dark:text-emerald-200 text-sm">{summary}</div>'
    )
    resp.headers["HX-Trigger"] = json.dumps(
        {
            "devicesUpdated": True,
            "showToast": {"message": summary, "type": "success"},
        }
    )
    return resp


@router.post("/devices/approve-bulk")
async def approve_bulk_jobs(
    request: Request,
    csrf_token: Annotated[str, Form()],
    next: Annotated[str, Form()] = "/",
):
    session = require_admin_csrf(request, csrf_token)
    await state_machine.approve_bulk(str(session.get("user", "Admin")))
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
    return RedirectResponse(url=safe_next, status_code=status.HTTP_303_SEE_OTHER)


@router.post("/devices/{device_id}/approve")
async def approve_single_job(
    request: Request,
    device_id: str,
    csrf_token: Annotated[str, Form()],
    next: Annotated[str, Form()] = "",
):
    session = require_admin_csrf(request, csrf_token)
    ok, msg = await state_machine.approve_job(device_id, str(session.get("user", "Admin")))
    if not ok:
        raise HTTPException(status_code=409, detail=msg)
    target = next if next.startswith("/") and not next.startswith("//") else f"/devices/{device_id}"
    return RedirectResponse(url=target, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/devices/{device_id}", response_class=HTMLResponse)
async def device_detail(request: Request, device_id: str):
    session = get_admin_session(request)
    if not session:
        return RedirectResponse(url="/auth/login", status_code=status.HTTP_302_FOUND)

    lang, theme = await _resolve_user_ui(request, session)
    async with get_db() as db:
        async with db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)) as cur:
            dev = await cur.fetchone()
        if not dev:
            raise HTTPException(status_code=404, detail="Gerät nicht gefunden.")
        async with db.execute(
            "SELECT * FROM orchestration_jobs WHERE device_id = ? ORDER BY created_at DESC LIMIT 1",
            (device_id,),
        ) as cur:
            latest_job = await cur.fetchone()
        async with db.execute(
            "SELECT * FROM audit_logs WHERE device_id = ? ORDER BY id DESC LIMIT 50",
            (device_id,),
        ) as cur:
            logs = [dict(r) for r in await cur.fetchall()]

        diagnoses = []
        state_history = []
        total_duration_seconds = 0
        if latest_job:
            async with db.execute(
                "SELECT * FROM ai_diagnoses WHERE job_id = ? ORDER BY created_at DESC",
                (latest_job["id"],),
            ) as cur:
                diagnoses = [dict(r) for r in await cur.fetchall()]
            async with db.execute(
                "SELECT * FROM job_state_history WHERE job_id = ? ORDER BY id ASC",
                (latest_job["id"],),
            ) as cur:
                raw_hist = [dict(r) for r in await cur.fetchall()]
            now_dt = datetime.now(timezone.utc)
            terminal_set = {"AUTOPILOT_READY", "LEASING_RETURN_READY", "FAILED", "CANCELLED", "DRY_RUN_COMPLETE"}
            for h in raw_hist:
                dur = h.get("duration_seconds")
                if dur is None and h.get("exited_at") is None and h.get("state") not in terminal_set:
                    try:
                        ent = datetime.fromisoformat(str(h["entered_at"]).replace("Z", "+00:00"))
                        if ent.tzinfo is None:
                            ent = ent.replace(tzinfo=timezone.utc)
                        dur = max(0, int((now_dt - ent).total_seconds()))
                    except Exception:
                        dur = 0
                h["calc_duration"] = dur if dur is not None else 0
                total_duration_seconds += h["calc_duration"]
                state_history.append(h)

    profile = await get_integration_profile()
    predefined_group_tags = [str(x).strip() for x in (profile.get("autopilot_group_tags") or []) if str(x).strip()]
    has_cmdb_writeback_failure = any(l.get("source") == "CMDB_WRITEBACK_FAILED" for l in logs)
    return templates.TemplateResponse(
        request,
        "device_detail.html",
        {
            "lang": lang,
            "theme": theme,
            "session": session,
            "profile": profile,
            "predefined_group_tags": predefined_group_tags,
            "has_cmdb_writeback_failure": has_cmdb_writeback_failure,
            "device": dict(dev),
            "latest_job": dict(latest_job) if latest_job else None,
            "logs": logs,
            "diagnoses": diagnoses,
            "state_history": state_history,
            "total_duration_seconds": total_duration_seconds,
        },
    )


@router.post("/devices/{device_id}/cmdb-status")
async def manual_cmdb_status_send(
    request: Request,
    device_id: str,
    csrf_token: Annotated[str, Form()],
    target_status: Annotated[str, Form()],
):
    session = require_admin_csrf(request, csrf_token)
    async with get_db() as db:
        async with db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)) as cur:
            dev = await cur.fetchone()
        if not dev:
            raise HTTPException(status_code=404, detail="Gerät nicht gefunden.")
        async with db.execute(
            "SELECT * FROM orchestration_jobs WHERE device_id = ? ORDER BY created_at DESC LIMIT 1",
            (device_id,),
        ) as cur:
            job = await cur.fetchone()

    await insert_audit_log(
        device_id=device_id,
        job_id=str(job["id"]) if job else None,
        source="ORCHESTRATOR",
        severity="INFO",
        state_at_event=str(dev["current_state"]),
        message=f"Manueller CMDB-Status '{target_status.strip()}' ausgelöst durch {session.get('user', 'Admin')}.",
    )
    await send_cmdb_writeback(
        target_status=target_status.strip(),
        serial_number=str(dev["serial_number"]),
        device_id=device_id,
        job_id=str(job["id"]) if job else None,
        cmdb_asset_id=str((job["cmdb_asset_id"] if job else None) or dev["cmdb_asset_id"] or ""),
        workflow_type=str(dev["workflow_type"] or "autopilot_refurbish"),
        rental_slip_number=str(dev["rental_slip_number"] or ""),
        completed_at=str(job["completed_at"] if job and job["completed_at"] else utc_now_iso()),
        is_dry_run=bool(job["is_dry_run"]) if job else False,
        state_at_event=str(dev["current_state"]),
    )
    return RedirectResponse(url=f"/devices/{device_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/devices/{device_id}/retry-cmdb-sync")
async def retry_cmdb_sync(
    request: Request,
    device_id: str,
    csrf_token: Annotated[str, Form()],
):
    require_admin_csrf(request, csrf_token)
    async with get_db() as db:
        async with db.execute(
            "SELECT id, state FROM orchestration_jobs WHERE device_id = ? ORDER BY created_at DESC LIMIT 1",
            (device_id,),
        ) as cur:
            job = await cur.fetchone()
    if job and job["state"] in ("AUTOPILOT_READY", "LEASING_RETURN_READY"):
        await trigger_auto_writeback_for_job(str(job["id"]), str(job["state"]))
    return RedirectResponse(url=f"/devices/{device_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/devices/{device_id}/diagnose", response_class=HTMLResponse)
async def trigger_ai_diagnosis(
    request: Request,
    device_id: str,
    csrf_token: Annotated[str, Form()],
):
    require_admin_csrf(request, csrf_token)
    async with get_db() as db:
        async with db.execute(
            "SELECT id FROM orchestration_jobs WHERE device_id = ? ORDER BY created_at DESC LIMIT 1",
            (device_id,),
        ) as cur:
            job = await cur.fetchone()
    if not job:
        return HTMLResponse('<div class="text-rose-500 text-sm">Kein Job gefunden.</div>', status_code=404)

    diag = await ai_analyzer.diagnose_job(str(job["id"]))
    if not diag:
        return HTMLResponse(
            '<div class="p-3 rounded-lg bg-amber-50 dark:bg-amber-950/60 border border-amber-300 dark:border-amber-700 text-amber-800 dark:text-amber-200 text-sm">'
            "KI-Analyse nicht verfügbar (API-Key prüfen oder keine Logs vorhanden).</div>"
        )
    return templates.TemplateResponse(request, "partials/ai_diagnosis_card.html", {"diag": diag})


@router.post("/devices/{device_id}/cancel")
async def cancel_device_job(
    request: Request,
    device_id: str,
    csrf_token: Annotated[str, Form()],
):
    session = require_admin_csrf(request, csrf_token)
    ok, msg = await state_machine.cancel_job(device_id, str(session.get("user", "Admin")))
    if not ok:
        raise HTTPException(status_code=409, detail=msg)
    return RedirectResponse(url=f"/devices/{device_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/devices/{device_id}/update")
async def update_device_metadata(
    request: Request,
    device_id: str,
    csrf_token: Annotated[str, Form()],
    ticket_ref: Annotated[str, Form()] = "",
    target_group_tag: Annotated[str, Form()] = "",
    rental_slip_number: Annotated[str, Form()] = "",
    lease_end_date: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
):
    session = require_admin_csrf(request, csrf_token)
    user = str(session.get("user", "Admin"))
    profile = await get_integration_profile()
    allowed_tags = [str(x).strip() for x in (profile.get("autopilot_group_tags") or []) if str(x).strip()]
    clean_tag = target_group_tag.strip()
    if clean_tag and allowed_tags and clean_tag not in allowed_tags:
        raise HTTPException(status_code=400, detail="Ungültiges Autopilot Group Tag.")

    clean_ticket = ticket_ref.strip() or None
    clean_slip = rental_slip_number.strip() or None
    clean_lease = lease_end_date.strip() or None
    clean_note = note.strip()
    now = utc_now_iso()

    async with get_db() as db:
        async with db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)) as cur:
            dev = await cur.fetchone()
        if not dev:
            raise HTTPException(status_code=404, detail="Gerät nicht gefunden.")
        async with db.execute(
            "SELECT * FROM orchestration_jobs WHERE device_id = ? ORDER BY created_at DESC LIMIT 1",
            (device_id,),
        ) as cur:
            latest_job = await cur.fetchone()

        changes: list[str] = []
        old_ticket = latest_job["ticket_ref"] if latest_job else None
        if clean_ticket != old_ticket:
            changes.append(f"Ticket: {old_ticket or '–'} -> {clean_ticket or '–'}")
        if allowed_tags and (clean_tag or None) != dev["target_group_tag"]:
            changes.append(f"Group Tag: {dev['target_group_tag'] or '–'} -> {clean_tag or '–'}")
        if clean_slip != dev["rental_slip_number"]:
            changes.append(f"Mietschein: {dev['rental_slip_number'] or '–'} -> {clean_slip or '–'}")
        if clean_lease != dev["lease_end_date"]:
            changes.append(f"Leasing-Ende: {dev['lease_end_date'] or '–'} -> {clean_lease or '–'}")

        new_tag_val = (clean_tag or None) if allowed_tags else dev["target_group_tag"]
        await db.execute(
            """
            UPDATE devices
            SET target_group_tag = ?, rental_slip_number = ?, lease_end_date = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_tag_val, clean_slip, clean_lease, now, device_id),
        )
        if latest_job:
            await db.execute(
                """
                UPDATE orchestration_jobs
                SET ticket_ref = ?, target_group_tag = ?, rental_slip_number = ?, lease_end_date = ?
                WHERE id = ?
                """,
                (clean_ticket, new_tag_val, clean_slip, clean_lease, latest_job["id"]),
            )
        await db.commit()

    if changes or clean_note:
        parts = []
        if changes:
            parts.append("Metadaten geändert (" + ", ".join(changes) + ")")
        if clean_note:
            parts.append(f"Notiz: {clean_note}")
        await insert_audit_log(
            device_id=device_id,
            job_id=str(latest_job["id"]) if latest_job else None,
            source="UI",
            severity="INFO",
            state_at_event=str(dev["current_state"]),
            message=f"{user}: " + " | ".join(parts),
        )
    return RedirectResponse(url=f"/devices/{device_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/devices/{device_id}/note")
async def add_device_note(
    request: Request,
    device_id: str,
    csrf_token: Annotated[str, Form()],
    note: Annotated[str, Form()],
):
    session = require_admin_csrf(request, csrf_token)
    clean_note = note.strip()
    if not clean_note:
        raise HTTPException(status_code=400, detail="Notiz darf nicht leer sein.")
    user = str(session.get("user", "Admin"))

    async with get_db() as db:
        async with db.execute("SELECT id, current_state FROM devices WHERE id = ?", (device_id,)) as cur:
            dev = await cur.fetchone()
        if not dev:
            raise HTTPException(status_code=404, detail="Gerät nicht gefunden.")
        async with db.execute(
            "SELECT id FROM orchestration_jobs WHERE device_id = ? ORDER BY created_at DESC LIMIT 1",
            (device_id,),
        ) as cur:
            latest_job = await cur.fetchone()

    await insert_audit_log(
        device_id=device_id,
        job_id=str(latest_job["id"]) if latest_job else None,
        source="NOTE",
        severity="INFO",
        state_at_event=str(dev["current_state"]),
        message=f"[{user}] {clean_note}",
    )
    return RedirectResponse(url=f"/devices/{device_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/devices/{device_id}/override-state")
async def override_device_state(
    request: Request,
    device_id: str,
    csrf_token: Annotated[str, Form()],
    target_state: Annotated[str, Form()],
    reason: Annotated[str, Form()],
):
    session = require_admin_csrf(request, csrf_token)
    if session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Nur Administratoren dürfen den Status manuell überschreiben.")

    allowed_override_states = {
        "PENDING_APPROVAL",
        "QUEUED",
        "PRE_FLIGHT",
        "BIOS_RESET_PENDING",
        "WIPING",
        "CLEANUP_CLOUD",
        "AUTOPILOT_READY",
        "LEASING_RETURN_READY",
        "FAILED",
        "CANCELLED",
    }
    clean_state = target_state.strip()
    clean_reason = reason.strip()
    if clean_state not in allowed_override_states:
        raise HTTPException(status_code=400, detail="Ungültiger Ziel-Status.")
    if not clean_reason:
        raise HTTPException(status_code=400, detail="Begründung ist für den Status-Override erforderlich.")

    user = str(session.get("user", "Admin"))
    now = utc_now_iso()
    terminal_states = {"AUTOPILOT_READY", "LEASING_RETURN_READY", "FAILED", "CANCELLED"}
    is_term = clean_state in terminal_states

    async with get_db() as db:
        async with db.execute("SELECT id, current_state FROM devices WHERE id = ?", (device_id,)) as cur:
            dev = await cur.fetchone()
        if not dev:
            raise HTTPException(status_code=404, detail="Gerät nicht gefunden.")
        async with db.execute(
            "SELECT id, state FROM orchestration_jobs WHERE device_id = ? ORDER BY created_at DESC LIMIT 1",
            (device_id,),
        ) as cur:
            latest_job = await cur.fetchone()

        old_state = str(dev["current_state"])
        await db.execute(
            "UPDATE devices SET current_state = ?, updated_at = ? WHERE id = ?",
            (clean_state, now, device_id),
        )
        if latest_job:
            await db.execute(
                """
                UPDATE orchestration_jobs
                SET state = ?, state_entered_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (clean_state, now, now if is_term else None, latest_job["id"]),
            )
            await record_state_transition(db, str(latest_job["id"]), clean_state, now, is_terminal=is_term)
        await db.commit()

    await insert_audit_log(
        device_id=device_id,
        job_id=str(latest_job["id"]) if latest_job else None,
        source="ADMIN_OVERRIDE",
        severity="WARN",
        state_at_event=clean_state,
        message=f"Manueller Status-Override durch {user}: {old_state} -> {clean_state}. Begründung: {clean_reason}",
    )
    return RedirectResponse(url=f"/devices/{device_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/devices/{device_id}/retry")
async def retry_device_job(
    request: Request,
    device_id: str,
    csrf_token: Annotated[str, Form()],
    ticket_ref: Annotated[str | None, Form()] = None,
    target_group_tag: Annotated[str | None, Form()] = None,
    rental_slip_number: Annotated[str | None, Form()] = None,
    lease_end_date: Annotated[str | None, Form()] = None,
):
    session = require_admin_csrf(request, csrf_token)
    now = utc_now_iso()
    new_job_id = str(uuid.uuid4())
    idem_key = f"manual-retry-{device_id}-{new_job_id}"
    triggered_by = str(session.get("user", "Admin"))

    async with get_db() as db:
        async with db.execute(
            "SELECT id, serial_number, current_state, workflow_type, rental_slip_number, lease_end_date, target_group_tag FROM devices WHERE id = ?",
            (device_id,),
        ) as cur:
            dev = await cur.fetchone()
        if not dev:
            raise HTTPException(status_code=404, detail="Gerät nicht gefunden.")
        if dev["current_state"] not in ("FAILED", "AI_DIAGNOSED", "CANCELLED"):
            raise HTTPException(status_code=409, detail="Retry nur für FAILED, AI_DIAGNOSED oder CANCELLED zulässig.")

        async with db.execute(
            "SELECT id, retry_count, is_dry_run, ticket_ref FROM orchestration_jobs WHERE device_id = ? ORDER BY created_at DESC LIMIT 1",
            (device_id,),
        ) as cur:
            prev_job = await cur.fetchone()

        prev_id = str(prev_job["id"]) if prev_job else None
        next_retry = int(prev_job["retry_count"]) + 1 if prev_job else 1
        is_dry = int(prev_job["is_dry_run"]) if prev_job else 0
        final_ticket = (ticket_ref.strip() or None) if ticket_ref is not None else (prev_job["ticket_ref"] if prev_job else None)
        final_slip = (rental_slip_number.strip() or None) if rental_slip_number is not None else dev["rental_slip_number"]
        final_lease = (lease_end_date.strip() or None) if lease_end_date is not None else dev["lease_end_date"]
        final_tag = (target_group_tag.strip() or None) if target_group_tag is not None else dev["target_group_tag"]

        await db.execute(
            "UPDATE devices SET current_state = 'QUEUED', rental_slip_number = ?, lease_end_date = ?, target_group_tag = ?, updated_at = ? WHERE id = ?",
            (final_slip, final_lease, final_tag, now, device_id),
        )
        await db.execute(
            """
            INSERT INTO orchestration_jobs (
                id, device_id, idempotency_key, ticket_ref, state, state_entered_at,
                retry_count, is_dry_run, triggered_by, previous_job_id,
                workflow_type, rental_slip_number, lease_end_date, target_group_tag, created_at
            ) VALUES (?, ?, ?, ?, 'QUEUED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_job_id,
                device_id,
                idem_key,
                final_ticket,
                now,
                next_retry,
                is_dry,
                triggered_by,
                prev_id,
                dev["workflow_type"] or "autopilot_refurbish",
                final_slip,
                final_lease,
                final_tag,
                now,
            ),
        )
        await record_state_transition(db, new_job_id, "QUEUED", now, is_terminal=False)
        await db.commit()

    await insert_audit_log(
        device_id=device_id,
        job_id=new_job_id,
        source="ORCHESTRATOR",
        severity="INFO",
        state_at_event="QUEUED",
        message=f"Neustart-Versuch #{next_retry} gestartet durch {triggered_by} (Vorheriger Job: {prev_id or '–'}).",
    )
    asyncio.create_task(state_machine.start_job(new_job_id))
    return RedirectResponse(url=f"/devices/{device_id}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/api/v1/export/audit.csv")
async def export_audit_csv(
    request: Request,
    state: str = "",
    serial: str = "",
    workflow_type: str = "",
    cols: Annotated[list[str] | None, Query()] = None,
):
    session = get_admin_session(request)
    if not session:
        raise HTTPException(status_code=401, detail="Anmeldung erforderlich.")

    lang, _ = await _resolve_user_ui(request, session)
    profile = await get_integration_profile()
    tz_setting = profile.get("timezone", "system")
    dt_fmt = profile.get("datetime_format", "%d.%m.%Y %H:%M:%S")
    valid_keys = [k for k, _ in ALL_CSV_COLUMNS]
    selected_cols = [c for c in (cols or valid_keys) if c in valid_keys]
    if not selected_cols:
        selected_cols = valid_keys

    where = "WHERE 1=1"
    params: list[str] = []
    if state.strip():
        where += " AND d.current_state = ?"
        params.append(state.strip())
    if serial.strip():
        where += " AND d.serial_number LIKE ?"
        params.append(f"%{serial.strip().upper()}%")
    if workflow_type.strip():
        where += " AND d.workflow_type = ?"
        params.append(workflow_type.strip())

    sql = f"""
        SELECT d.serial_number, d.manufacturer, d.model, d.workflow_type,
               d.target_group_tag, d.rental_slip_number, d.lease_end_date, d.current_state,
               d.cleanup_autopilot_done, d.cleanup_entra_done,
               j.ticket_ref, j.triggered_by, j.completed_at, j.is_dry_run,
               (SELECT COUNT(*) FROM audit_logs a WHERE a.device_id = d.id AND a.source = 'CLIENT_PS' AND a.exit_code = 0) AS bios_ok,
               (SELECT COUNT(*) FROM audit_logs a WHERE a.device_id = d.id AND a.state_at_event = 'WIPING') AS wipe_ok
        FROM devices d
        LEFT JOIN orchestration_jobs j ON j.id = (
            SELECT j2.id FROM orchestration_jobs j2 WHERE j2.device_id = d.id ORDER BY j2.created_at DESC LIMIT 1
        )
        {where}
        ORDER BY d.updated_at DESC
        LIMIT 5000
    """
    async with get_db() as db:
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()

    col_label_map = {k: t(lbl, lang) for k, lbl in ALL_CSV_COLUMNS}
    yes_txt = t("msg.yes", lang)
    no_txt = t("msg.no", lang)

    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow([col_label_map[k] for k in selected_cols])

    for r in rows:
        wf_key = f"workflow.{r['workflow_type'] or 'autopilot_refurbish'}"
        intune_done = r["current_state"] in ("AUTOPILOT_READY", "CLEANUP_CLOUD", "LEASING_RETURN_READY")
        row_map = {
            "serial": r["serial_number"],
            "model": f"{r['manufacturer'] or ''} {r['model'] or ''}".strip(),
            "workflow": t(wf_key, lang),
            "group_tag": r["target_group_tag"] or "",
            "rental_slip": r["rental_slip_number"] or "",
            "lease_end": r["lease_end_date"] or "",
            "ticket": r["ticket_ref"] or "",
            "status": r["current_state"],
            "bios_reset": yes_txt if r["bios_ok"] else no_txt,
            "remote_wipe": yes_txt if r["wipe_ok"] else no_txt,
            "intune_del": yes_txt if intune_done else no_txt,
            "autopilot_del": yes_txt if r["cleanup_autopilot_done"] else no_txt,
            "entra_del": yes_txt if r["cleanup_entra_done"] else no_txt,
            "triggered_by": r["triggered_by"] or "",
            "completed_at": format_dt(r["completed_at"], tz_setting=tz_setting, fmt=dt_fmt, empty_default=""),
            "dry_run": yes_txt if r["is_dry_run"] else no_txt,
        }
        writer.writerow([row_map[k] for k in selected_cols])

    export_filename = now_local_dt(tz_setting).strftime("DeviceFlow_Export_%Y-%m-%d_%H-%M-%S.csv")
    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return StreamingResponse(
        iter([csv_bytes]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{export_filename}"'},
    )
