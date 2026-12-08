English | [Deutsch](README.de.md)

# DeviceFlow

**DeviceFlow** is a lightweight, Docker-based orchestrator for **Windows Autopilot Refurbishment** (Hybrid → Cloud-Native) and **Leasing Returns** powered by Microsoft Intune, Entra ID, and any ITIL/CMDB system.

---

## 1. Overview & Key Features

- **Strict Workflow Separation:**
  - **Cloud-Native Refurbishment (`autopilot_refurbish`):** Pre-flight check, optional BIOS password reset, Intune remote wipe, Autopilot Group Tag assignment, and cleanup of stale cloud objects.
  - **Leasing Return (`leasing_return`):** Dedicated `/leasing` view with rental slip number (`rental_slip_number`), lease end date, batch A4 landscape handover protocol (`/leasing/print`), and full removal from Intune, Windows Autopilot, and Entra ID.
- **Per-State Duration Tracking (`job_state_history`):** Automatically records time spent in every orchestration state, displaying active durations in tables and a complete state timeline with total duration on `/devices/{id}`.
- **Built-in Demo Data (Dry-Run):** Admins can seed **1,000 randomized demo devices** (`is_demo = 1`, `is_dry_run = 1`) with one click in `/settings` and remove them cleanly at any time—without triggering real Microsoft Graph calls or touching production data.
- **Automatic Data Retention:** Configurable retention period (default: **365 days**) in `/settings` with a daily background cleanup job and manual trigger (`POST /settings/run-retention`). Active jobs and `PENDING_APPROVAL` are never touched.
- **Modern Bilingual UI:** Light & Dark mode, full German & English (`DE` / `EN`) UI, locally hosted Font Awesome 6 icons (no external CDN dependency), configurable timezone (`TZ`) & date format, plus live system health and ring-buffer logs at `/status`.

---

## 2. Architecture & Tech Stack

| Component | Technology | Purpose |
| --- | --- | --- |
| **Backend & API** | FastAPI (Python 3.12), `httpx`, `aiosqlite` | State machine, REST webhooks, OIDC/RBAC, MultiFernet encryption |
| **Database** | SQLite in **WAL mode** (`PRAGMA journal_mode = WAL`) | Persistence for devices, jobs, `job_state_history`, `audit_logs`, config |
| **Frontend** | Jinja2, HTMX, Alpine.js, Tailwind CSS, local Font Awesome 6 | Reactive tables, auto-refresh (10s), modals, print protocols |
| **Reverse Proxy** | Caddy 2.8 (`docker/Caddyfile`) | Automatic HTTPS / TLS termination in front of `orchestrator:8000` |
| **Containers** | Docker & Docker Compose | Named volume (`orchestrator_data:/data`), non-root user (`10001`), healthcheck |

---

## 3. Prerequisites

- **Docker Engine** & **Docker Compose v2**
- For production device actions: **Microsoft Entra ID** (App Registration) & **Microsoft Intune**
- For UI evaluation or dry-run demos, **no** cloud credentials are required (complete setup and seed 1,000 demo devices in `/settings`).

---

## 4. Quick Start (3-Minute Installation)

1. **Clone the repository and create `.env`:**
   ```bash
   git clone https://github.com/mrvectorr/DeviceFlow.git
   cd DeviceFlow
   cp .env.example .env
   ```

2. **Generate cryptographic keys in `.env`:**
   ```bash
   # FERNET_MASTER_KEY (32-byte URL-safe Base64)
   python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

   # SESSION_SECRET (64-char Hex)
   python3 -c "import secrets; print(secrets.token_hex(32))"
   ```
   For local evaluation set `APP_BASE_URL=https://localhost`, `DOMAIN_NAME=localhost`, and `TZ=Europe/Berlin`. Leave `SETUP_BOOTSTRAP_TOKEN=` empty.

3. **Build and start containers:**
   ```bash
   docker compose -f docker/docker-compose.yml up -d --build orchestrator caddy
   ```

4. **Initial setup & demo data:**
   - Read the generated bootstrap token from container logs:
     ```bash
     docker logs autopilot-orchestrator | grep "FIRST-RUN SETUP BOOTSTRAP TOKEN" -A 2
     ```
   - Open `https://localhost/setup/auth`, enter the token, and complete the 4-step wizard.
   - Go to **Settings (`/settings`) → Demo & Test Data** and click **“Seed 1,000 Demo Devices”** to explore the dashboard, leasing handover protocol, archive, statistics, and CSV export immediately.

---

## 5. Microsoft Entra ID & Intune Setup (Step-by-Step)

### App Registration & API Permissions
1. In **Microsoft Entra Admin Center**, open **App registrations → New registration** (e.g. `DeviceFlow-Orchestrator`).
2. Under **Authentication**, add Web redirect URI:
   `https://<your-domain>/auth/callback`
3. Under **Certificates & secrets**, create a **Client secret** and note down `Tenant ID`, `Client ID`, and `Client Secret` for the DeviceFlow setup.
4. Under **API permissions → Add a permission → Microsoft Graph → Application permissions**, add these exact permissions:
   - `DeviceManagementManagedDevices.ReadWrite.All`
   - `DeviceManagementManagedDevices.PrivilegedOperations.All`
   - `DeviceManagementServiceConfig.ReadWrite.All`
   - `GroupMember.ReadWrite.All`
   - `Device.ReadWrite.All`
5. Click **Grant admin consent** for your tenant.

### Pre-Wipe Group & Autopilot Group Tags
- **Pre-Wipe Group:** Create a security group in Entra ID (e.g. `SG-Autopilot-PreWipe-Pending`) and enter its Object ID in `/settings` under *PreWipe Entra Group ID*. Devices are temporarily added to this group before wipe (e.g. for Intune Remediation scripts clearing BIOS passwords) and automatically removed afterward.
- **Autopilot Group Tags:** Optionally configure comma-separated Group Tags in `/settings` (e.g. `Cloud-Native, Kiosk`). They appear as a safe dropdown in the start modal and device properties, and apply in Intune under **Devices → Enrollment → Windows Autopilot devices** or dynamic Entra groups.

---

## 6. CMDB Integration (Inbound Webhook & Outbound Writeback)

### Inbound Webhook (`POST /api/v1/webhooks/cmdb`)
Incoming status changes from your CMDB trigger the matching workflow automatically or queue them (`PENDING_APPROVAL`) based on your mapping in `/settings`:

```bash
curl -X POST "https://localhost/api/v1/webhooks/cmdb" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <YOUR_WEBHOOK_API_KEY>" \
  -d '{
    "serial_number": "PF4X9K12",
    "cmdb_status": "Refurbish",
    "cmdb_asset_id": "AST-10421",
    "ticket_ref": "INC-2026-44120"
  }'
```

For leasing returns, you can additionally pass `rental_slip_number` and `lease_end_date` (`YYYY-MM-DD`).

### Outbound CMDB Writeback
On successful completion (`AUTOPILOT_READY` or `LEASING_RETURN_READY`, never on `FAILED`), DeviceFlow can automatically write back the final status via `PATCH`, `PUT`, or `POST` to Freshservice, ServiceNow, Jira Assets, Snipe-IT, or any generic REST endpoint.

**Available placeholders for URL patterns & payload templates:**
- `{{target_status}}` – Target status from workflow mapping
- `{{serial_number}}` – Device serial number
- `{{cmdb_asset_id}}` – CMDB asset ID
- `{{workflow_type}}` – `autopilot_refurbish` or `leasing_return`
- `{{rental_slip_number}}` – Rental slip number (leasing returns)
- `{{completed_at}}` – Completion timestamp

---

## 7. Security, Roles (RBAC) & Data Retention

- **Role Model (`admin` vs. `helpdesk`):**
  - `admin`: Full access to `/settings`, CMDB/Graph credentials, manual state overrides (`POST /devices/{id}/override-state`), retention execution, demo data controls, and admin live logs.
  - `helpdesk`: Operational dashboard, device start, approvals (`PENDING_APPROVAL`), metadata edits, notes, retries, and exports (`403 Forbidden` on admin-only endpoints).
- **Dry-Run Protection:** Configurable globally in `/settings` or per job; demo data always runs with `is_dry_run = 1`.
- **Data Retention (365 Days):** Finished jobs (`AUTOPILOT_READY`, `LEASING_RETURN_READY`, `FAILED`, `CANCELLED`), orphaned devices, and old audit logs are automatically purged daily after `retention_days` (30–3650 days).
- **SQLite Backup & Restore:**
  ```bash
  # Create a consistent online backup from the running container
  docker exec autopilot-orchestrator sqlite3 /data/orchestrator.db ".backup '/data/backups/manual_backup.db'"
  docker cp autopilot-orchestrator:/data/backups/manual_backup.db ./backup_deviceflow.db

  # Restore (stop container first)
  docker compose -f docker/docker-compose.yml stop orchestrator
  docker cp ./backup_deviceflow.db autopilot-orchestrator:/data/orchestrator.db
  docker compose -f docker/docker-compose.yml start orchestrator
  ```

---

## 8. License & Maintainer

- **License:** [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE)  
  DeviceFlow is free open-source software. If you distribute modified versions or run it as a network service / SaaS, your modifications must also be disclosed under AGPL-3.0.
- **Maintainer:** [@mrvectorr](https://github.com/mrvectorr)
- **Security Reports:** See [SECURITY.md](SECURITY.md)
