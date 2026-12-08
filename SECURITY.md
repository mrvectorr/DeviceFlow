# Security Policy

[English](#english) | [Deutsch](#deutsch)

---

## English

### Security Architecture of DeviceFlow

DeviceFlow is designed for secure operation in enterprise environments:

- **Role-Based Access Control (RBAC):** Strict separation between `admin` (system configuration, manual state overrides, demo data seeding, retention cleanup) and `helpdesk` (operational dashboard, device start/approval, metadata updates, notes, retries).
- **CSRF Protection:** All state-changing POST endpoints validate cryptographically signed session cookies (`itsdangerous`) and CSRF tokens using constant-time comparison.
- **Secret Encryption:** Sensitive credentials (Entra client secret, BIOS admin password, CMDB/AI API keys) are encrypted in SQLite using `MultiFernet` (AES-128-CBC + HMAC-SHA256).
- **SQLite WAL & Isolation:** WAL mode with `busy_timeout`, parameterized SQL queries without string concatenation, and automated retention cleanup.
- **PII Redaction:** Tokens, secrets, and email addresses are automatically redacted before sending error logs to optional AI diagnosis or notification webhooks.

### Reporting a Vulnerability

Please do **not** report security vulnerabilities through public GitHub issues. Report them confidentially via **GitHub Security Advisories**:

- Repository: `https://github.com/mrvectorr/DeviceFlow/security/advisories/new`
- Maintainer: [@mrvectorr](https://github.com/mrvectorr)

Please include the affected component, reproduction steps, and potential impact. You will receive a prompt response.

---

## Deutsch

### Sicherheitsarchitektur von DeviceFlow

DeviceFlow ist auf sicheren Betrieb in Unternehmensumgebungen ausgelegt:

- **Rollenbasierte Zugriffskontrolle (RBAC):** Strikte Trennung zwischen `admin` (Systemkonfiguration, Status-Overrides, Demo-Daten, Retention) und `helpdesk` (operatives Dashboard, Gerätestart/-freigabe, Metadaten-Bearbeitung, Notizen, Retry).
- **CSRF-Schutz:** Alle zustandsändernden POST-Endpunkte prüfen kryptografisch signierte Session-Cookies (`itsdangerous`) und CSRF-Tokens im Constant-Time-Vergleich.
- **Geheimnis-Verschlüsselung:** Sensible Zugangsdaten (Entra Client-Secret, BIOS-Admin-Passwort, CMDB-/KI-Keys) werden per `MultiFernet` (AES-128-CBC + HMAC-SHA256) verschlüsselt in SQLite gespeichert.
- **SQLite WAL & Isolation:** WAL-Modus mit `busy_timeout`, parametrisierte SQL-Queries ohne String-Konkatenation sowie automatische Datenbereinigung nach Ablauf der Aufbewahrungsdauer.
- **PII-Redaction:** Tokens, Secrets und E-Mail-Adressen werden vor dem Versand an die optionale KI-Fehlerdiagnose oder Benachrichtigungs-Webhooks automatisch maskiert.

### Sicherheitslücken melden

Bitte melde Sicherheitslücken **nicht** über öffentliche GitHub-Issues, sondern vertraulich über **GitHub Security Advisories**:

- Repository: `https://github.com/mrvectorr/DeviceFlow/security/advisories/new`
- Maintainer: [@mrvectorr](https://github.com/mrvectorr)

Beschreibe nach Möglichkeit die betroffene Komponente, die Reproduktionsschritte und die potenzielle Auswirkung. Du erhältst zeitnah eine Rückmeldung.
