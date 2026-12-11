<#
.SYNOPSIS
    Installs ha_dashboard onto a Kindle connected via USB Mass Storage (Windows).
.DESCRIPTION
    Auto-detects the mounted Kindle USB drive (or uses -KindleDrive), copies extensions\ha_dashboard
    with UNIX LF line endings (UTF-8 without BOM), and configures HA_URL/HA_TOKEN in the Kindle
    copy of config.sh without ever modifying the repository template.
#>

[CmdletBinding()]
param(
    [string]$KindleDrive = "",
    [string]$EnvFile = "f:\Projekte\home-assistant\.env",
    [string]$HaUrl = "",
    [string]$HaToken = "",
    [string]$DashboardPath = "",
    [switch]$EnableAutostartFlag,
    [switch]$NonInteractive
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$LocalExtDir = Join-Path $ProjectRoot "extensions\ha_dashboard"

if (-not (Test-Path $LocalExtDir)) {
    throw "Extension directory not found: $LocalExtDir"
}

function Find-KindleMount {
    $removable = Get-CimInstance Win32_LogicalDisk -Filter "DriveType=2" -ErrorAction SilentlyContinue
    foreach ($d in $removable) {
        $root = "$($d.DeviceID)\"
        if ($d.VolumeName -like "*Kindle*") {
            return $root
        }
        if ((Test-Path (Join-Path $root "documents")) -and ((Test-Path (Join-Path $root "extensions")) -or (Test-Path (Join-Path $root "system")))) {
            return $root
        }
    }
    return $null
}

$targetRoot = $KindleDrive.Trim()
if ($targetRoot) {
    if ($targetRoot -match "^[A-Za-z]:?$") {
        $targetRoot = $targetRoot.TrimEnd(":") + ":\"
    }
} else {
    $targetRoot = Find-KindleMount
}

if (-not $targetRoot -or -not (Test-Path $targetRoot)) {
    throw "Kein Kindle-USB-Laufwerk gefunden. Bitte Kindle im USB-Massenspeicher-Modus verbinden oder -KindleDrive <Pfad> angeben."
}

$resolvedUrl = ""
$resolvedToken = ""
if ($EnvFile -and (Test-Path $EnvFile)) {
    foreach ($line in (Get-Content $EnvFile -Encoding UTF8)) {
        if ($line -match "^\s*HOMEASSISTANT_URL\s*=\s*(.+)$") {
            $resolvedUrl = $matches[1].Trim().Trim('"').Trim("'").TrimEnd("/")
        } elseif ($line -match "^\s*HOMEASSISTANT_TOKEN\s*=\s*(.+)$") {
            $resolvedToken = $matches[1].Trim().Trim('"').Trim("'")
        }
    }
}
if ($HaUrl) { $resolvedUrl = $HaUrl.Trim().TrimEnd("/") }
if ($HaToken) { $resolvedToken = $HaToken.Trim() }

if (-not $resolvedUrl -and -not $NonInteractive) {
    $resolvedUrl = (Read-Host "Home Assistant URL (z. B. http://192.168.178.204)").Trim().TrimEnd("/")
}
if (-not $resolvedToken -and -not $NonInteractive) {
    $resolvedToken = (Read-Host "Home Assistant Long-Lived Access Token").Trim()
}

$destExtDir = Join-Path $targetRoot "extensions\ha_dashboard"
New-Item -ItemType Directory -Path (Join-Path $destExtDir "bin") -Force | Out-Null

# Remove legacy files if upgrading an older installation
foreach ($old in @("buttons.json", "upstart", "dashboard.log")) {
    $oldPath = Join-Path $destExtDir $old
    if (Test-Path $oldPath) {
        Remove-Item -LiteralPath $oldPath -Recurse -Force
    }
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$files = Get-ChildItem -Path $LocalExtDir -Recurse -File | Where-Object {
    $_.FullName -notmatch "\\__pycache__(\\|$)" -and $_.Extension -notmatch "^\.(pyc|pyo|log)$"
}

foreach ($f in $files) {
    $rel = $f.FullName.Substring($LocalExtDir.Length + 1)
    $dst = Join-Path $destExtDir $rel
    $dstParent = Split-Path -Parent $dst
    if (-not (Test-Path $dstParent)) {
        New-Item -ItemType Directory -Path $dstParent -Force | Out-Null
    }

    $raw = [System.IO.File]::ReadAllText($f.FullName, [System.Text.Encoding]::UTF8)
    $lf = $raw -replace "`r`n", "`n"
    if ($rel.Replace("\", "/") -eq "config.sh") {
        if ($resolvedUrl) {
            $lf = [regex]::Replace($lf, '(?m)^HA_URL=".*"$', "HA_URL=`"$resolvedUrl`"")
            $lf = [regex]::Replace($lf, '(?m)^HA_PROBE_URL=".*"$', "HA_PROBE_URL=`"$resolvedUrl/`"")
        }
        if ($resolvedToken) {
            $lf = [regex]::Replace($lf, '(?m)^HA_TOKEN=".*"$', "HA_TOKEN=`"$resolvedToken`"")
        }
        if ($DashboardPath) {
            $lf = [regex]::Replace($lf, '(?m)^HA_DASHBOARD_PATH=".*"$', "HA_DASHBOARD_PATH=`"$DashboardPath`"")
        }
    }
    [System.IO.File]::WriteAllText($dst, $lf, $utf8NoBom)
}

if ($EnableAutostartFlag) {
    $flagPath = Join-Path $destExtDir "autostart"
    [System.IO.File]::WriteAllText($flagPath, "", $utf8NoBom)
}

Write-Host ""
Write-Host "USB-Installation abgeschlossen: $destExtDir ($($files.Count) Dateien, UNIX-LF, HA_TOKEN=$([bool]$resolvedToken))"
Write-Host "Nächste Schritte auf dem Kindle:"
Write-Host "  1. Kindle sicher am PC auswerfen und USB-Kabel trennen."
Write-Host "  2. KUAL öffnen -> 'HA Dashboard' -> 'Touch-Dashboard starten'."
Write-Host "  3. Für Autostart nach Neustart: in KUAL -> 'Autostart-Dienst installieren' tippen (oder per SSH install_autostart.ps1 ausführen)."
