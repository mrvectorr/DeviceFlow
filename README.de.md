[English](README.md) | Deutsch

# DeviceFlow

**DeviceFlow** ist ein leichtgewichtiger, Docker-basierter Orchestrator für **Windows Autopilot Refurbishment** (Hybrid → Cloud-Native) und **Leasing-Rückgaben** über Microsoft Intune, Entra ID und beliebige ITIL-/CMDB-Systeme.

---

## 1. Überblick & Kernfunktionen

- **Strikte Workflow-Trennung:**
  - **Cloud-Native Refurbishment (`autopilot_refurbish`):** Pre-Flight-Check, optionaler BIOS-Passwort-Reset, Remote-Wipe in Intune, Zuweisung von Autopilot Group Tags und Bereinigung veralteter Cloud-Objekte.
  - **Leasing-Rückgabe (`leasing_return`):** Eigener Bereich `/leasing` mit Mietscheinnummer (`rental_slip_number`), Leasing-Enddatum, Sammel-Übergabeprotokoll als druckfertiges A4-Querformat-PDF (`/leasing/print`) sowie vollständiger Entfernung aus Intune, Windows Autopilot und Entra ID.
- **Status-Zeitmessung (`job_state_history`):** Misst automatisch die Verweildauer in jedem Orchestrierungs-Status und zeigt aktive Dauern in den Tabellen sowie eine vollständige Status-Zeitleiste inkl. Gesamtdauer in den Geräteeigenschaften (`/devices/{id}`).
- **Integrierte Demo-Daten (Dry-Run):** Admins können in `/settings` per Klick **1.000 randomisierte Demo-Geräte** (`is_demo = 1`, `is_dry_run = 1`) einspielen und jederzeit rückstandslos wieder entfernen – ohne echte Microsoft-Graph-Aufrufe oder Beeinflussung produktiver Daten.
- **Automatische Datenbereinigung (Data Retention):** Konfigurierbare Aufbewahrungsdauer (Standard: **365 Tage**) in `/settings` mit täglichem Hintergrund-Job und manueller Sofort-Bereinigung (`POST /settings/run-retention`). Aktive Jobs und `PENDING_APPROVAL` bleiben unberührt.
- **Moderne, zweisprachige Oberfläche:** Light- & Dark-Mode, vollständige DE/EN-UI, lokal gehostete Font-Awesome-6-Icons (ohne externe CDN-Abhängigkeit), konfigurierbare Zeitzone (`TZ`) & Datumsformat, sowie Live-Systemstatus und Ringbuffer-Logs unter `/status`.

---

## 2. Architektur & Tech-Stack

| Komponente | Technologie | Aufgabe |
| --- | --- | --- |
| **Backend & API** | FastAPI (Python 3.12), `httpx`, `aiosqlite` | State-Machine, REST-Webhooks, OIDC/RBAC, MultiFernet-Verschlüsselung |
| **Datenbank** | SQLite im **WAL-Modus** (`PRAGMA journal_mode = WAL`) | Persistenz für Geräte, Jobs, `job_state_history`, `audit_logs`, Konfiguration |
| **Frontend** | Jinja2, HTMX, Alpine.js, Tailwind CSS, lokales Font Awesome 6 | Reaktive Tabellen, Auto-Refresh (10s), Modals, Druckansichten |
| **Reverse Proxy** | Caddy 2.8 (`docker/Caddyfile`) | Automatisches HTTPS / TLS-Terminierung vor `orchestrator:8000` |
| **Container** | Docker & Docker Compose | Benanntes Volume (`orchestrator_data:/data`), Non-Root-User (`10001`), Healthcheck |

---

## 3. Voraussetzungen

- **Docker Engine** & **Docker Compose v2**
- Für produktive Geräte-Aktionen: **Microsoft Entra ID** (App-Registrierung) & **Microsoft Intune**
- Für reine Tests, UI-Evaluation oder Dry-Run-Demos sind **keine** Cloud-Credentials erforderlich (Setup abschließen und in `/settings` die 1.000 Demo-Geräte einspielen).

---

## 4. Schnellstart (Installation in 3 Minuten)

1. **Repository klonen und `.env` anlegen:**
   ```bash
   git clone https://github.com/mrvectorr/DeviceFlow.git
   cd DeviceFlow
   cp .env.example .env
   ```

2. **Kryptografische Schlüssel in `.env` setzen:**
   ```bash
   # FERNET_MASTER_KEY (32-Byte URL-safe Base64)
   python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

   # SESSION_SECRET (64-Zeichen Hex)
   python3 -c "import secrets; print(secrets.token_hex(32))"
   ```
   Setze für lokalen Betrieb `APP_BASE_URL=https://localhost`, `DOMAIN_NAME=localhost` und `TZ=Europe/Berlin`. Lasse `SETUP_BOOTSTRAP_TOKEN=` leer.

3. **Container bauen und starten:**
   ```bash
   docker compose -f docker/docker-compose.yml up -d --build orchestrator caddy
   ```

4. **Ersteinrichtung & Demo-Daten testen:**
   - Bootstrap-Token aus den Logs auslesen:
     ```bash
     docker logs autopilot-orchestrator | grep "FIRST-RUN SETUP BOOTSTRAP TOKEN" -A 2
     ```
   - Im Browser `https://localhost/setup/auth` öffnen, Token eingeben und den 4-Schritte-Assistenten abschließen.
   - Anschließend unter **Einstellungen (`/settings`) → Demo- & Testdaten** auf **„1.000 Demo-Geräte einspielen“** klicken, um Dashboard, Leasing-Übergabeprotokoll, Archiv, Statistik und CSV-Export sofort mit realistischen Daten zu testen.

---

## 5. Microsoft Entra ID & Intune Einrichtung (Schritt-für-Schritt)

### App-Registrierung & API-Berechtigungen
1. Öffne im **Microsoft Entra Admin Center** den Bereich **App-Registrierungen → Neue Registrierung** (Name z. B. `DeviceFlow-Orchestrator`).
2. Hinterlege unter **Authentifizierung** als Web-Redirect-URI:
   `https://<deine-domain>/auth/callback`
3. Erstelle unter **Zertifikate & Geheimnisse** ein neues **Client-Secret** und notiere dir `Tenant ID`, `Client ID` und `Client Secret` für das DeviceFlow-Setup.
4. Füge unter **API-Berechtigungen → Berechtigung hinzufügen → Microsoft Graph → Anwendungsberechtigungen (Application Permissions)** exakt folgende Berechtigungen hinzu:
   - `DeviceManagementManagedDevices.ReadWrite.All`
   - `DeviceManagementManagedDevices.PrivilegedOperations.All`
   - `DeviceManagementServiceConfig.ReadWrite.All`
   - `GroupMember.ReadWrite.All`
   - `Device.ReadWrite.All`
5. Klicke anschließend auf **Administratorzustimmung für Mandant erteilen (Grant admin consent)**.

### Pre-Wipe-Gruppe & Autopilot Group Tags
- **Pre-Wipe-Gruppe:** Lege in Entra ID eine Sicherheitsgruppe (z. B. `SG-Autopilot-PreWipe-Pending`) an und trage deren Object ID in `/settings` unter *PreWipe Entra Group ID* ein. Geräte werden vor dem Wipe temporär in diese Gruppe aufgenommen (z. B. für Intune-Remediation-Skripte zum Entfernen von BIOS-Passwörtern) und danach automatisch wieder entfernt.
- **Autopilot Group Tags:** Pflege in `/settings` optional kommagetrennte Group Tags (z. B. `Cloud-Native, Kiosk`). Diese stehen im Start-Modal und in den Geräteeigenschaften als sicheres Dropdown zur Verfügung und greifen in Intune unter **Geräte → Registrierung → Windows-Autopilot-Geräte** bzw. in dynamischen Entra-Gruppen.

---

## 6. CMDB-Integration (Inbound Webhook & Outbound Writeback)

### Inbound Webhook (`POST /api/v1/webhooks/cmdb`)
Eingehende Statusänderungen aus deiner CMDB lösen je nach Mapping in `/settings` automatisch oder über die Warteschlange (`PENDING_APPROVAL`) den passenden Workflow aus:

```bash
curl -X POST "https://localhost/api/v1/webhooks/cmdb" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <DEIN_WEBHOOK_API_KEY>" \
  -d '{
    "serial_number": "PF4X9K12",
    "cmdb_status": "Refurbish",
    "cmdb_asset_id": "AST-10421",
    "ticket_ref": "INC-2026-44120"
  }'
```

Für Leasing-Rückgaben können zusätzlich `rental_slip_number` und `lease_end_date` (`YYYY-MM-DD`) übergeben werden.

### Outbound CMDB-Writeback
Bei erfolgreichem Abschluss (`AUTOPILOT_READY` bzw. `LEASING_RETURN_READY`, niemals bei `FAILED`) kann DeviceFlow den Zielstatus automatisch per `PATCH`, `PUT` oder `POST` in Freshservice, ServiceNow, Jira Assets, Snipe-IT oder jeden generischen REST-Endpoint zurückschreiben.

**Verfügbare Platzhalter im URL-Muster & Payload-Template:**
- `{{target_status}}` – Zielstatus laut Workflow-Mapping
- `{{serial_number}}` – Seriennummer des Geräts
- `{{cmdb_asset_id}}` – Asset-ID aus der CMDB
- `{{workflow_type}}` – `autopilot_refurbish` oder `leasing_return`
- `{{rental_slip_number}}` – Mietscheinnummer (bei Leasing-Rückgabe)
- `{{completed_at}}` – Abschlusszeitpunkt

---

## 7. Sicherheit, Rollen (RBAC) & Datenaufbewahrung

- **Rollenmodell (`admin` vs. `helpdesk`):**
  - `admin`: Vollzugriff auf `/settings`, CMDB-/Graph-Credentials, manuelle Status-Overrides (`POST /devices/{id}/override-state`), Retention-Ausführung, Demo-Daten-Steuerung und Admin-Live-Logs.
  - `helpdesk`: Operatives Dashboard, Gerätestart, Freigabe (`PENDING_APPROVAL`), Metadaten-Bearbeitung, Notizen, Retry und Exporte (`403 Forbidden` auf Admin-Endpunkte).
- **Dry-Run-Schutz:** Global in `/settings` oder pro Job aktivierbar; Demo-Daten laufen immer mit `is_dry_run = 1`.
- **Datenaufbewahrung (365 Tage):** Beendete Vorgänge (`AUTOPILOT_READY`, `LEASING_RETURN_READY`, `FAILED`, `CANCELLED`), verwaiste Geräte und alte Audit-Logs werden nach Ablauf von `retention_days` (30–3650 Tage) täglich automatisch bereinigt.
- **SQLite Backup & Restore:**
  ```bash
  # Konsistentes Online-Backup aus dem laufenden Container erstellen
  docker exec autopilot-orchestrator sqlite3 /data/orchestrator.db ".backup '/data/backups/manual_backup.db'"
  docker cp autopilot-orchestrator:/data/backups/manual_backup.db ./backup_deviceflow.db

  # Restore (Container vorher stoppen)
  docker compose -f docker/docker-compose.yml stop orchestrator
  docker cp ./backup_deviceflow.db autopilot-orchestrator:/data/orchestrator.db
  docker compose -f docker/docker-compose.yml start orchestrator
  ```

---

## 8. Lizenz & Maintainer

- **Lizenz:** [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE)  
  DeviceFlow ist freie Open-Source-Software. Bei Weitergabe oder beim Betrieb als Netzwerkdienst/SaaS müssen angepasste Versionen ebenfalls unter den Bedingungen der AGPL-3.0 offengelegt werden.
- **Maintainer:** [@mrvectorr](https://github.com/mrvectorr)
- **Sicherheitsmeldungen:** Siehe [SECURITY.md](SECURITY.md)
