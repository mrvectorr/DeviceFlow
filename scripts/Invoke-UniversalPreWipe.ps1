<#
.SYNOPSIS
    Universelles Zero-Touch Pre-Wipe Skript (Lenovo, Dell, HP, Surface) für Intune Remediations.
.DESCRIPTION
    Läuft als SYSTEM (64-bit). Unterstützt:
    - Modus A (intune_native): Keine Secrets im Skript; prüft TPM 2.0, Secure Boot, Boot-Order und Hash.
    - Modus B (mtls_jit): Optionaler Just-in-Time BIOS-Passwort-Abruf über mTLS-Client-Zertifikat.
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$OrchestratorBaseUrl,

    [ValidateSet("intune_native", "mtls_jit")]
    [string]$BiosMode = "intune_native"
)

$ErrorActionPreference = "Stop"
$RegMarkerPath = "HKLM:\SOFTWARE\AutopilotOrchestrator"

if ((Get-ItemProperty -Path $RegMarkerPath -Name "PreWipeDone" -ErrorAction SilentlyContinue).PreWipeDone -eq 1) {
    Write-Output "PreWipe bereits durchgeführt."
    exit 0
}

function Get-AzureAdDeviceId {
    try {
        $dsreg = dsregcmd /status | Out-String
        if ($dsreg -match "DeviceId\s*:\s*([0-9a-fA-F\-]{36})") {
            return $Matches[1].Trim()
        }
    } catch {}
    return ""
}

function Get-ClientMtlsCertificate {
    param([string]$SerialNumber)
    $certs = Get-ChildItem -Path "Cert:\LocalMachine\My" | Where-Object {
        $_.HasPrivateKey -and ($_.Subject -match [regex]::Escape($SerialNumber))
    } | Sort-Object NotAfter -Descending
    return $certs | Select-Object -First 1
}

function Clear-BiosPasswordIfNeeded {
    param(
        [string]$Manufacturer,
        [string]$BiosAdminPassword
    )
    if ([string]::IsNullOrWhiteSpace($BiosAdminPassword)) {
        return $true
    }

    if ($Manufacturer -match "Lenovo") {
        $wmi = Get-CimInstance -Namespace "root\wmi" -ClassName "Lenovo_SetBiosSetting" -ErrorAction Stop
        $save = Get-CimInstance -Namespace "root\wmi" -ClassName "Lenovo_SaveBiosSettings" -ErrorAction Stop
        $res1 = Invoke-CimMethod -InputObject $wmi -MethodName "SetBiosSetting" -Arguments @{ parameter = "SecurityMode,0,$BiosAdminPassword,ascii,us" }
        $res2 = Invoke-CimMethod -InputObject $save -MethodName "SaveBiosSettings" -Arguments @{ parameter = "$BiosAdminPassword,ascii,us" }
        return ($res1.return -eq "Success" -and $res2.return -eq "Success")
    }
    elseif ($Manufacturer -match "Dell") {
        $cctk = "${env:ProgramFiles(x86)}\Dell\Command Configure\X86_64\cctk.exe"
        if (-not (Test-Path $cctk)) { $cctk = "${env:ProgramFiles}\Dell\Command Configure\X86_64\cctk.exe" }
        if (-not (Test-Path $cctk)) { throw "Dell CCTK (cctk.exe) nicht gefunden." }
        & $cctk --ValSetupPwd="$BiosAdminPassword" --SetupPwd="" | Out-Null
        return ($LASTEXITCODE -eq 0)
    }
    elseif ($Manufacturer -match "HP|Hewlett") {
        if (-not (Get-Module -ListAvailable -Name "HP.ClientManagement")) {
            throw "HP.ClientManagement Modul nicht installiert."
        }
        Import-Module HP.ClientManagement -ErrorAction Stop
        Set-HPBIOSSetupPassword -Password $BiosAdminPassword -NewPassword ""
        return $true
    }
    elseif ($Manufacturer -match "Microsoft") {
        # Surface: Verwaltung erfolgt über Intune DFCI / SEMM
        return $true
    }
    return $false
}

$Serial = (Get-CimInstance Win32_BIOS).SerialNumber.Trim().ToUpper()
$Manufacturer = (Get-CimInstance Win32_ComputerSystem).Manufacturer.Trim()
$AzureAdDeviceId = Get-AzureAdDeviceId
$ExitCode = 0
$BiosPwCleared = $true
$Details = ""
$ClientCert = $null

try {
    if ($BiosMode -eq "mtls_jit") {
        $ClientCert = Get-ClientMtlsCertificate -SerialNumber $Serial
        if (-not $ClientCert) {
            throw "Kein passendes mTLS-Client-Zertifikat für Seriennummer $Serial gefunden."
        }
        $SecretBody = @{ serial_number = $Serial } | ConvertTo-Json
        $SecretResp = Invoke-RestMethod -Uri "$($OrchestratorBaseUrl.TrimEnd('/'))/api/v1/client/bios-secret" `
            -Method POST -ContentType "application/json" -Body $SecretBody -Certificate $ClientCert
        $BiosPw = [string]$SecretResp.bios_admin_pw
        try {
            $BiosPwCleared = Clear-BiosPasswordIfNeeded -Manufacturer $Manufacturer -BiosAdminPassword $BiosPw
        } finally {
            $BiosPw = $null
            Remove-Variable -Name BiosPw -ErrorAction SilentlyContinue
            [System.GC]::Collect()
        }
    }

    $TpmReady = [bool](Get-Tpm -ErrorAction SilentlyContinue).TpmReady
    $SecureBoot = [bool](Confirm-SecureBootUEFI -ErrorAction SilentlyContinue)
    $BcdOut = (bcdedit /enum "{fwbootmgr}" 2>&1 | Out-String)
    $BootOrderOk = ($BcdOut -match "bootmgr" -or $LASTEXITCODE -eq 0)
    $HashRaw = (Get-CimInstance -Namespace "root/cimv2/mdm/dmmap" -ClassName "MDM_DevDetail_Ext01" -ErrorAction SilentlyContinue).DeviceHardwareData
    $HashSha256 = ""
    if ($HashRaw) {
        $Bytes = [System.Text.Encoding]::UTF8.GetBytes($HashRaw)
        $HashSha256 = ([System.Security.Cryptography.SHA256]::Create().ComputeHash($Bytes) | ForEach-Object { $_.ToString("x2") }) -join ""
    }
} catch {
    $ExitCode = 1
    $BiosPwCleared = $false
    $TpmReady = $false
    $SecureBoot = $false
    $BootOrderOk = $false
    $HashSha256 = ""
    $Details = $_.Exception.Message
}

$CallbackPayload = @{
    serial_number        = $Serial
    azure_ad_device_id   = $AzureAdDeviceId
    manufacturer         = $Manufacturer
    exit_code            = $ExitCode
    bios_pw_cleared      = $BiosPwCleared
    tpm_ready            = $TpmReady
    secure_boot          = $SecureBoot
    boot_order_ok        = $BootOrderOk
    hardware_hash_sha256 = $HashSha256
    details              = $Details
} | ConvertTo-Json

$InvokeParams = @{
    Uri         = "$($OrchestratorBaseUrl.TrimEnd('/'))/api/v1/callbacks/bios"
    Method      = "POST"
    ContentType = "application/json"
    Body        = $CallbackPayload
}
if ($ClientCert) {
    $InvokeParams["Certificate"] = $ClientCert
}

Invoke-RestMethod @InvokeParams | Out-Null

if ($ExitCode -eq 0 -and $BiosPwCleared -and $TpmReady -and $SecureBoot -and $BootOrderOk) {
    New-Item -Path $RegMarkerPath -Force | Out-Null
    Set-ItemProperty -Path $RegMarkerPath -Name "PreWipeDone" -Value 1 -Type DWord
    exit 0
}
exit 1
