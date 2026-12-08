import asyncio
import json
import ssl
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx
import jwt

from app.security import get_secret_config

REQUIRED_GRAPH_SCOPES = [
    "DeviceManagementManagedDevices.ReadWrite.All",
    "DeviceManagementManagedDevices.PrivilegedOperations.All",
    "DeviceManagementServiceConfig.ReadWrite.All",
    "GroupMember.ReadWrite.All",
    "Device.ReadWrite.All",
]

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"


@dataclass
class GraphCallMeta:
    ok: bool
    http_status: int | None
    request_id: str | None
    raw_payload: str
    error_category: str | None = None  # NETWORK_PROXY | TLS_CERT_ERROR | INVALID_CREDENTIALS | MISSING_ADMIN_CONSENT | GRAPH_API_ERROR


@dataclass
class GraphTestResult:
    ok: bool
    error_category: str | None = None
    message: str = ""
    granted_scopes: list[str] = field(default_factory=list)
    missing_scopes: list[str] = field(default_factory=list)


def _classify_transport_error(exc: Exception) -> tuple[str, str]:
    msg = str(exc)
    if isinstance(exc, httpx.ConnectError) and (
        "CERTIFICATE_VERIFY_FAILED" in msg or isinstance(exc.__cause__, ssl.SSLError)
    ):
        return (
            "TLS_CERT_ERROR",
            f"TLS-Zertifikatsprüfung fehlgeschlagen (ggf. SSL_CERT_FILE für Proxy-CA setzen): {msg}",
        )
    if "SSL" in msg.upper() or "CERTIFICATE" in msg.upper():
        return (
            "TLS_CERT_ERROR",
            f"TLS-/Zertifikatsfehler: {msg}",
        )
    return (
        "NETWORK_PROXY",
        f"Netzwerk-/Proxy-Verbindungsfehler (HTTP_PROXY/HTTPS_PROXY prüfen): {msg}",
    )


class GraphClient:
    def __init__(self) -> None:
        self._token: str | None = None
        self._token_expires_at: float = 0.0

    def _new_http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            trust_env=True,
            http2=True,
            timeout=httpx.Timeout(30.0, connect=10.0),
        )

    async def _fetch_token(
        self, tenant_id: str, client_id: str, client_secret: str
    ) -> tuple[str | None, GraphCallMeta]:
        token_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
        data = {
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": "https://graph.microsoft.com/.default",
            "grant_type": "client_credentials",
        }
        try:
            async with self._new_http_client() as client:
                resp = await client.post(token_url, data=data)
                req_id = resp.headers.get("x-ms-request-id") or resp.headers.get("request-id")
                if resp.status_code != 200:
                    return None, GraphCallMeta(
                        ok=False,
                        http_status=resp.status_code,
                        request_id=req_id,
                        raw_payload=resp.text,
                        error_category="INVALID_CREDENTIALS",
                    )
                body = resp.json()
                access_token = body.get("access_token", "")
                expires_in = int(body.get("expires_in", 3599))
                self._token = access_token
                self._token_expires_at = time.monotonic() + max(60, expires_in - 60)
                return access_token, GraphCallMeta(
                    ok=True,
                    http_status=200,
                    request_id=req_id,
                    raw_payload="token_acquired",
                )
        except httpx.HTTPError as exc:
            cat, detail = _classify_transport_error(exc)
            return None, GraphCallMeta(
                ok=False,
                http_status=None,
                request_id=None,
                raw_payload=detail,
                error_category=cat,
            )

    async def _get_cached_token(self) -> tuple[str | None, GraphCallMeta | None]:
        if self._token and time.monotonic() < self._token_expires_at:
            return self._token, None
        tenant_id = await get_secret_config("azure_tenant_id")
        client_id = await get_secret_config("azure_client_id")
        client_secret = await get_secret_config("azure_client_secret")
        if not tenant_id or not client_id or not client_secret:
            return None, GraphCallMeta(
                ok=False,
                http_status=None,
                request_id=None,
                raw_payload="Entra ID Credentials fehlen in SQLite-Konfiguration.",
                error_category="INVALID_CREDENTIALS",
            )
        token, meta = await self._fetch_token(tenant_id, client_id, client_secret)
        return token, None if token else meta

    async def test_connection_and_permissions(
        self, tenant_id: str, client_id: str, client_secret: str
    ) -> GraphTestResult:
        token, meta = await self._fetch_token(tenant_id.strip(), client_id.strip(), client_secret.strip())
        if not token:
            return GraphTestResult(
                ok=False,
                error_category=meta.error_category,
                message=meta.raw_payload,
            )
        try:
            claims = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError as exc:
            return GraphTestResult(
                ok=False,
                error_category="INVALID_CREDENTIALS",
                message=f"Access-Token konnte nicht dekodiert werden: {exc}",
            )

        roles = claims.get("roles") or []
        if not isinstance(roles, list):
            roles = []
        granted = sorted(set(str(r) for r in roles))
        missing = [scope for scope in REQUIRED_GRAPH_SCOPES if scope not in granted]
        if missing:
            return GraphTestResult(
                ok=False,
                error_category="MISSING_ADMIN_CONSENT",
                message=(
                    "Token abgerufen, aber folgende Application Permissions / Admin Consent fehlen: "
                    + ", ".join(missing)
                ),
                granted_scopes=granted,
                missing_scopes=missing,
            )
        return GraphTestResult(
            ok=True,
            message="Verbindung erfolgreich und alle 5 Least-Privilege Graph Permissions aktiv.",
            granted_scopes=granted,
            missing_scopes=[],
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, GraphCallMeta]:
        token, err_meta = await self._get_cached_token()
        if not token:
            return None, err_meta  # type: ignore[return-value]

        url = f"{GRAPH_BASE_URL}{path}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                async with self._new_http_client() as client:
                    resp = await client.request(method, url, headers=headers, json=json_body)
                    req_id = resp.headers.get("request-id") or resp.headers.get("x-ms-request-id")
                    raw_text = resp.text

                    if resp.status_code in (429, 503) and attempt < max_attempts:
                        retry_after_raw = resp.headers.get("Retry-After", "5")
                        try:
                            delay = min(60.0, max(1.0, float(retry_after_raw)))
                        except ValueError:
                            delay = 5.0 * attempt
                        await asyncio.sleep(delay)
                        continue

                    if 200 <= resp.status_code < 300:
                        parsed = resp.json() if raw_text.strip() else {}
                        return parsed, GraphCallMeta(
                            ok=True,
                            http_status=resp.status_code,
                            request_id=req_id,
                            raw_payload=raw_text or "{}",
                        )
                    category = "MISSING_ADMIN_CONSENT" if resp.status_code == 403 else "GRAPH_API_ERROR"
                    return None, GraphCallMeta(
                        ok=False,
                        http_status=resp.status_code,
                        request_id=req_id,
                        raw_payload=raw_text,
                        error_category=category,
                    )
            except httpx.HTTPError as exc:
                if attempt < max_attempts:
                    await asyncio.sleep(2.0 * attempt)
                    continue
                cat, detail = _classify_transport_error(exc)
                return None, GraphCallMeta(
                    ok=False,
                    http_status=None,
                    request_id=None,
                    raw_payload=detail,
                    error_category=cat,
                )
        return None, GraphCallMeta(
            ok=False,
            http_status=None,
            request_id=None,
            raw_payload="Maximalanzahl an Graph-Wiederholungsversuchen überschritten.",
            error_category="GRAPH_API_ERROR",
        )

    async def get_managed_device_by_serial(self, serial_number: str) -> tuple[dict[str, Any] | None, GraphCallMeta]:
        escaped = serial_number.replace("'", "''")
        flt = quote(f"serialNumber eq '{escaped}'", safe="'=")
        data, meta = await self._request(
            "GET",
            f"/deviceManagement/managedDevices?$filter={flt}"
            "&$select=id,serialNumber,azureADDeviceId,manufacturer,model,lastSyncDateTime,operatingSystem",
        )
        if not meta.ok or data is None:
            return None, meta
        items = data.get("value") or []
        return (items[0] if items else None), meta

    async def get_managed_device_by_id(self, intune_device_id: str) -> tuple[dict[str, Any] | None, GraphCallMeta]:
        data, meta = await self._request(
            "GET",
            f"/deviceManagement/managedDevices/{intune_device_id}?$select=id,serialNumber,lastSyncDateTime",
        )
        return data, meta

    async def get_autopilot_identity_by_serial(self, serial_number: str) -> tuple[dict[str, Any] | None, GraphCallMeta]:
        escaped = serial_number.replace("'", "''")
        flt = quote(f"contains(serialNumber,'{escaped}')", safe="'(),")
        data, meta = await self._request(
            "GET",
            f"/deviceManagement/windowsAutopilotDeviceIdentities?$filter={flt}",
        )
        if not meta.ok or data is None:
            return None, meta
        items = [x for x in (data.get("value") or []) if str(x.get("serialNumber", "")).upper() == serial_number.upper()]
        return (items[0] if items else None), meta

    async def resolve_entra_object_id(self, azure_ad_device_id: str) -> tuple[str | None, GraphCallMeta]:
        escaped = azure_ad_device_id.replace("'", "''")
        flt = quote(f"deviceId eq '{escaped}'", safe="'=")
        data, meta = await self._request(
            "GET",
            f"/devices?$filter={flt}&$select=id,deviceId,displayName",
        )
        if not meta.ok or data is None:
            return None, meta
        items = data.get("value") or []
        if not items:
            return None, meta
        return str(items[0]["id"]), meta

    async def add_device_to_group(self, group_id: str, entra_object_id: str) -> GraphCallMeta:
        payload = {"@odata.id": f"{GRAPH_BASE_URL}/directoryObjects/{entra_object_id}"}
        _, meta = await self._request("POST", f"/groups/{group_id}/members/$ref", json_body=payload)
        if not meta.ok and meta.http_status == 400 and "already exist" in meta.raw_payload.lower():
            meta.ok = True
            meta.error_category = None
        return meta

    async def remove_device_from_group(self, group_id: str, entra_object_id: str) -> GraphCallMeta:
        _, meta = await self._request("DELETE", f"/groups/{group_id}/members/{entra_object_id}/$ref")
        if not meta.ok and meta.http_status == 404:
            meta.ok = True
            meta.error_category = None
        return meta

    async def sync_managed_device(self, intune_device_id: str) -> GraphCallMeta:
        _, meta = await self._request("POST", f"/deviceManagement/managedDevices/{intune_device_id}/syncDevice")
        return meta

    async def wipe_managed_device(self, intune_device_id: str) -> GraphCallMeta:
        payload = {
            "keepEnrollmentData": False,
            "keepUserData": False,
            "useProtectedWipe": False,
        }
        _, meta = await self._request(
            "POST",
            f"/deviceManagement/managedDevices/{intune_device_id}/wipe",
            json_body=payload,
        )
        return meta

    async def delete_autopilot_identity(self, autopilot_identity_id: str) -> GraphCallMeta:
        _, meta = await self._request(
            "DELETE",
            f"/deviceManagement/windowsAutopilotDeviceIdentities/{autopilot_identity_id}",
        )
        if not meta.ok and meta.http_status == 404:
            meta.ok = True
            meta.error_category = None
        return meta

    async def delete_entra_device(self, entra_object_id: str) -> GraphCallMeta:
        _, meta = await self._request("DELETE", f"/devices/{entra_object_id}")
        if not meta.ok and meta.http_status == 404:
            meta.ok = True
            meta.error_category = None
        return meta

    async def update_autopilot_group_tag(self, autopilot_identity_id: str, group_tag: str) -> GraphCallMeta:
        _, meta = await self._request(
            "POST",
            f"/deviceManagement/windowsAutopilotDeviceIdentities/{autopilot_identity_id}/updateDeviceProperties",
            json_body={"groupTag": group_tag.strip()},
        )
        return meta


graph_client = GraphClient()
