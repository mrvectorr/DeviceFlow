# Zero-Touch Autopilot Orchestrator – Setup Guide (< 20 Minutes)

## 1. Microsoft Entra ID Setup
1. **App Registration:** Open [entra.microsoft.com](https://entra.microsoft.com) -> **Identity** -> **Applications** -> **App registrations** -> **+ New registration**.
   - Name: `ZeroTouch-Autopilot-Orchestrator`, Account type: *Single tenant*.
   - Redirect URI (Web): `https://<YOUR-DOMAIN>/auth/callback` (local test: `http://localhost:8000/auth/callback`).
2. **Client Secret:** Under **Certificates & secrets** -> **+ New client secret** -> copy the **Value**.
3. **Graph Application Permissions:** Under **API permissions** -> **+ Add a permission** -> **Microsoft Graph** -> **Application permissions**:
   - `DeviceManagementManagedDevices.ReadWrite.All`
   - `DeviceManagementManagedDevices.PrivilegedOperations.All`
   - `DeviceManagementServiceConfig.ReadWrite.All` *(required for Leasing Return: delete Autopilot identity)*
   - `GroupMember.ReadWrite.All`
   - `Device.ReadWrite.All` *(required for Leasing Return: delete Entra device object)*
   - Click **Grant admin consent**.
4. **Administrative Unit & PreWipe Group:**
   - Create security group `SG-Autopilot-PreWipe-Pending` (*Assigned*) and copy its **Object ID**.
   - Optionally assign it to an Administrative Unit to scope `GroupMember.ReadWrite.All`.
5. **Admin & Helpdesk RBAC Groups:** Create `SG-Autopilot-Orchestrator-Admins` and `SG-Autopilot-Orchestrator-Helpdesk`, and enable **Token configuration** -> **+ Add groups claim** -> *Security groups*.

---

## 2. Microsoft Intune Setup
1. **Intune Remediation:** Open [intune.microsoft.com](https://intune.microsoft.com) -> **Devices** -> **Scripts and remediations** -> **+ Create**.
   - **Name:** `ZeroTouch-Autopilot-PreWipe`
   - **Detection script:** `scripts/Detect-PreWipe.ps1`
   - **Remediation script:** `scripts/Invoke-UniversalPreWipe.ps1` with `-OrchestratorBaseUrl "https://<YOUR-DOMAIN>"`.
   - **Options:** *Run using logged-on credentials:* **No** (`SYSTEM`), *Run script in 64-bit PowerShell:* **Yes**.
   - **Assignments:** Assign exclusively to `SG-Autopilot-PreWipe-Pending`.
2. **Autopilot Deployment Profile (Wi-Fi Zero-Touch):** *User-Driven*, *Microsoft Entra joined*, *Standard user*, *Allow pre-provisioned deployment:* **No**, Name template: `NB-%SERIAL%`.
3. **Enrollment Status Page (ESP):** *Block device use until all apps and profiles are installed:* **Yes** (core apps only), Timeout: `60` min, *Allow users to reset device if installation error occurs:* **Yes**.

---

## 3. Host Startup (Linux & Windows WSL2)
```bash
cp .env.example .env
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
cd docker && docker compose up -d
docker logs autopilot-orchestrator | grep BOOTSTRAP
```
Open `https://<YOUR-DOMAIN>/setup`, enter the bootstrap token, and complete the 4-step wizard.

---

## 4. Microsoft Teams Notifications
1. Open your target channel in **Microsoft Teams** -> **...** -> **Workflows**.
2. Select **Post to a channel when a webhook request is received**.
3. Copy the generated **Webhook URL**, paste it into **Settings -> Notifications**, and click **Send Test Message**.
