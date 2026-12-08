# Zero-Touch Autopilot Orchestrator – Setup Guide (< 20 Minuten)

## 1. Microsoft Entra ID Einrichtung
1. **App Registration:** Öffne [entra.microsoft.com](https://entra.microsoft.com) -> **Identity** -> **Applications** -> **App registrations** -> **+ New registration**.
   - Name: `ZeroTouch-Autopilot-Orchestrator`, Kontotyp: *Single tenant*.
   - Redirect URI (Web): `https://<DEINE-DOMAIN>/auth/callback` (für lokalen Test: `http://localhost:8000/auth/callback`).
2. **Client Secret:** Unter **Certificates & secrets** -> **+ New client secret** anlegen und **Value** kopieren.
3. **Least-Privilege Graph Permissions:** Unter **API permissions** -> **+ Add a permission** -> **Microsoft Graph** -> **Application permissions**:
   - `DeviceManagementManagedDevices.ReadWrite.All`
   - `DeviceManagementManagedDevices.PrivilegedOperations.All`
   - `DeviceManagementServiceConfig.ReadWrite.All` *(erforderlich für Leasing-Rückgabe: Löschen der Autopilot-Identität)*
   - `GroupMember.ReadWrite.All`
   - `Device.ReadWrite.All` *(erforderlich für Leasing-Rückgabe: Löschen des Entra-Geräteobjekts)*
   - Danach **Grant admin consent** klicken.
4. **Administrative Unit & PreWipe-Gruppe (Empfohlen):**
   - Erstelle unter **Identity** -> **Groups** die Sicherheitsgruppe `SG-Autopilot-PreWipe-Pending` (Mitgliedschaft: *Assigned*) und notiere die **Object ID**.
   - Optional: Weise die Gruppe einer **Administrative Unit** zu, um `GroupMember.ReadWrite.All` auf diese AU zu begrenzen.
5. **Admin-Gruppe für OIDC SSO:** Erstelle `SG-Autopilot-Orchestrator-Admins`, füge IT-Admins hinzu und aktiviere unter der App Registration -> **Token configuration** -> **+ Add groups claim** -> *Security groups*.

---

## 2. Microsoft Intune Einrichtung
1. **Intune Remediation erstellen:** Öffne [intune.microsoft.com](https://intune.microsoft.com) -> **Devices** -> **Scripts and remediations** -> **+ Create**.
   - **Name:** `ZeroTouch-Autopilot-PreWipe`
   - **Detection script:** Inhalt von `scripts/Detect-PreWipe.ps1` einfügen (gibt `exit 1` zurück, solange `PreWipeDone != 1`).
   - **Remediation script:** Inhalt von `scripts/Invoke-UniversalPreWipe.ps1` einfügen und `-OrchestratorBaseUrl "https://<DEINE-DOMAIN>"` setzen.
   - **Optionen:** *Run using logged-on credentials:* **No** (`SYSTEM`), *Run script in 64-bit PowerShell:* **Yes**.
   - **Assignments:** Ausschließlich der Gruppe `SG-Autopilot-PreWipe-Pending` zuweisen (Zeitplan: *Hourly*).
2. **Autopilot Deployment Profile (WLAN Zero-Touch):**
   - *User-Driven*, *Microsoft Entra joined*, *Standard user*, *Allow pre-provisioned deployment:* **No**, Name template: `NB-%SERIAL%`.
3. **Enrollment Status Page (ESP):**
   - *Block device use until all apps and profiles are installed:* **Yes** (nur Basis-Apps), Timeout: `60` Min., *Allow users to reset device if installation error occurs:* **Yes**.

---

## 3. Host-Start (Linux & Windows WSL2)
1. **`.env` vorbereiten:**
   ```bash
   cp .env.example .env
   python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
   Trage den generierten Key in `FERNET_MASTER_KEY`, einen langen Zufalls-String in `SESSION_SECRET` und deine Domain in `DOMAIN_NAME` / `APP_BASE_URL` ein.
2. **Starten:**
   ```bash
   cd docker
   docker compose up -d
   ```
3. **Bootstrap-Token auslesen & Wizard abschließen:**
   ```bash
   docker logs autopilot-orchestrator | grep BOOTSTRAP
   ```
   Öffne `https://<DEINE-DOMAIN>/setup`, gib den Token ein und durchlaufe Schritt 1–4.

---

## 4. Lokaler Smoke-Test (API & Idempotenz)
```bash
# 1. Healthcheck
curl -fsS http://localhost:8000/healthz

# 2. ITIL-Webhook testen (API-Key aus Wizard Step 2 einsetzen)
curl -i -X POST "http://localhost:8000/api/v1/webhooks/itsm/generic" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: DEIN_WIZARD_API_KEY" \
  -H "Idempotency-Key: smoke-test-001" \
  -d '{"serial_number":"PF3X9K12","ticket_ref":"SMOKE-001"}'
```
*(Erwartung: `202 Accepted` beim ersten Aufruf, `200 OK` mit `duplicate_ignored` beim zweiten Aufruf mit demselben `Idempotency-Key`.)*

---

## 5. Microsoft Teams Benachrichtigungen einrichten
1. Öffne deinen Ziel-Kanal in **Microsoft Teams** $\rightarrow$ Klicke auf **...** $\rightarrow$ **Workflows**.
2. Wähle die Vorlage **„In einem Kanal posten, wenn eine Webhook-Anforderung empfangen wird“** (Power Automate).
3. Wähle Team und Kanal, erstelle den Workflow und kopiere die generierte **Webhook-URL**.
4. Füge die URL im Orchestrator unter **Einstellungen $\rightarrow$ Benachrichtigungen** ein und klicke auf **Test-Nachricht senden**.
