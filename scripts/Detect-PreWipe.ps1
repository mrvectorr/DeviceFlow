<#
.SYNOPSIS
    Intune Remediation Detection-Skript für Zero-Touch Pre-Wipe.
.DESCRIPTION
    Gibt Exit 0 zurück, wenn der Pre-Wipe bereits gemeldet wurde.
    Gibt Exit 1 zurück, solange der Pre-Wipe noch aussteht, damit Intune
    Invoke-UniversalPreWipe.ps1 ausführt.
#>

$RegMarkerPath = "HKLM:\SOFTWARE\AutopilotOrchestrator"
$Done = (Get-ItemProperty -Path $RegMarkerPath -Name "PreWipeDone" -ErrorAction SilentlyContinue).PreWipeDone

if ($Done -eq 1) {
    Write-Output "Pre-Wipe bereits abgeschlossen."
    exit 0
}

Write-Output "Pre-Wipe ausstehend – Remediation wird ausgelöst."
exit 1
