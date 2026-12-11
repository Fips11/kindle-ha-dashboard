<#
.SYNOPSIS
    Installs or updates the ha_dashboard KUAL extension on a Kindle via SSH.
.DESCRIPTION
    Transfers extensions\ha_dashboard\ via Windows OpenSSH using Base64 with UNIX LF
    normalization. Reads HOMEASSISTANT_URL and HOMEASSISTANT_TOKEN from .env (or parameters)
    and injects them ONLY into the remote /mnt/us/extensions/ha_dashboard/config.sh.
#>

[CmdletBinding()]
param(
    [string]$KindleHost = "192.168.178.58",
    [int]$Port = 22,
    [string]$User = "root",
    [string]$EnvFile = "f:\Projekte\home-assistant\.env",
    [string]$HaUrl = "",
    [string]$HaToken = "",
    [string]$DashboardPath = "",
    [switch]$InstallUpstart,
    [switch]$RestartTouch
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$LocalExtDir = Join-Path $ProjectRoot "extensions\ha_dashboard"
$RemoteExtDir = "/mnt/us/extensions/ha_dashboard"

if (-not (Test-Path $LocalExtDir)) {
    throw "Extension directory not found: $LocalExtDir"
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

$files = Get-ChildItem -Path $LocalExtDir -Recurse -File | Where-Object {
    $_.FullName -notmatch "\\__pycache__(\\|$)" -and $_.Extension -notmatch "^\.(pyc|pyo|log)$"
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$lines = New-Object System.Collections.Generic.List[string]
$lines.Add("set -e")
$lines.Add("export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
$lines.Add("mkdir -p `"$RemoteExtDir/bin`"")
$lines.Add("rm -rf `"$RemoteExtDir/buttons.json`" `"$RemoteExtDir/upstart`" `"$RemoteExtDir/dashboard.log`"")

foreach ($f in $files) {
    $rel = $f.FullName.Substring($LocalExtDir.Length + 1).Replace("\", "/")
    $remotePath = "$RemoteExtDir/$rel"
    $remoteParent = $remotePath.Substring(0, $remotePath.LastIndexOf("/"))
    $raw = [System.IO.File]::ReadAllText($f.FullName, [System.Text.Encoding]::UTF8)
    $lf = $raw -replace "`r`n", "`n"

    if ($rel -eq "config.sh") {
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

    $b64 = [Convert]::ToBase64String($utf8NoBom.GetBytes($lf))
    $lines.Add("mkdir -p `"$remoteParent`" && printf '%s' '$b64' | base64 -d > `"$remotePath`"")
}

$lines.Add("chmod +x `"$RemoteExtDir/bin/`"*.sh `"$RemoteExtDir/bin/`"*.py")

if ($InstallUpstart) {
    $lines.Add("/bin/sh `"$RemoteExtDir/bin/install_autostart.sh`" install")
}

if ($RestartTouch) {
    $lines.Add("QUIET_STATUS=1 /bin/sh `"$RemoteExtDir/bin/dashboard.sh`" stop || true")
    $lines.Add("/bin/sh `"$RemoteExtDir/bin/dashboard.sh`" touch")
}

$lines.Add("ls -laR `"$RemoteExtDir`"")

Write-Host "Installing $($files.Count) files to $RemoteExtDir on ${KindleHost}:${Port} (HA_TOKEN injected=$([bool]$resolvedToken), Upstart=$InstallUpstart, Restart=$RestartTouch)..."
$remoteScript = ($lines -join "`n") + "`n"
$remoteScript | ssh -o BatchMode=yes -o ConnectTimeout=8 -p $Port "$User@$KindleHost" "tr -d '\r' | sh"
if ($LASTEXITCODE -ne 0) {
    throw "SSH install failed with exit code $LASTEXITCODE"
}
