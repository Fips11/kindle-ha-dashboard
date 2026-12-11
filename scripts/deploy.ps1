<#
.SYNOPSIS
    Deploys the ha_dashboard KUAL extension (and optional Upstart unit) to the Kindle PW2.
.DESCRIPTION
    Transfers extensions\ha_dashboard\ via Windows OpenSSH (Port 22 with id_ed25519) using Base64
    with UNIX LF normalization. Injects HOMEASSISTANT_URL and HOMEASSISTANT_TOKEN from .env ONLY
    into the remote /mnt/us/extensions/ha_dashboard/config.sh on the Kindle.
#>

[CmdletBinding()]
param(
    [string]$KindleHost = "192.168.178.58",
    [int]$Port = 22,
    [string]$User = "root",
    [string]$EnvFile = "f:\Projekte\home-assistant\.env",
    [switch]$InstallUpstart,
    [switch]$RestartTouch
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$LocalExtDir = Join-Path $ProjectRoot "extensions\ha_dashboard"
$UpstartSrc = Join-Path $ProjectRoot "system\upstart\ha-dashboard.conf"
$RemoteExtDir = "/mnt/us/extensions/ha_dashboard"

if (-not (Test-Path $LocalExtDir)) {
    throw "Extension directory not found: $LocalExtDir"
}

$haUrl = ""
$haToken = ""
if (Test-Path $EnvFile) {
    foreach ($line in (Get-Content $EnvFile -Encoding UTF8)) {
        if ($line -match "^\s*HOMEASSISTANT_URL\s*=\s*(.+)$") {
            $haUrl = $matches[1].Trim().Trim('"').Trim("'").TrimEnd("/")
        } elseif ($line -match "^\s*HOMEASSISTANT_TOKEN\s*=\s*(.+)$") {
            $haToken = $matches[1].Trim().Trim('"').Trim("'")
        }
    }
}

$files = Get-ChildItem -Path $LocalExtDir -Recurse -File | Where-Object {
    $_.FullName -notmatch "\\__pycache__(\\|$)" -and $_.Extension -notmatch "^\.(pyc|pyo|log)$"
}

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
        if ($haUrl) {
            $lf = [regex]::Replace($lf, '(?m)^HA_URL=".*"$', "HA_URL=`"$haUrl`"")
            $lf = [regex]::Replace($lf, '(?m)^HA_PROBE_URL=".*"$', "HA_PROBE_URL=`"$haUrl/`"")
        }
        if ($haToken) {
            $lf = [regex]::Replace($lf, '(?m)^HA_TOKEN=".*"$', "HA_TOKEN=`"$haToken`"")
        }
    }

    $b64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($lf))
    $lines.Add("mkdir -p `"$remoteParent`" && printf '%s' '$b64' | base64 -d > `"$remotePath`"")
}

$lines.Add("chmod +x `"$RemoteExtDir/bin/`"*.sh `"$RemoteExtDir/bin/`"*.py")

if ($InstallUpstart) {
    if (-not (Test-Path $UpstartSrc)) {
        throw "Upstart unit file not found: $UpstartSrc"
    }
    $upRaw = [System.IO.File]::ReadAllText($UpstartSrc, [System.Text.Encoding]::UTF8) -replace "`r`n", "`n"
    $upB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($upRaw))
    $lines.Add("set +e")
    $lines.Add("upstart_rc=0")
    $lines.Add("/usr/sbin/mntroot rw || upstart_rc=`$?")
    $lines.Add("if [ `"`$upstart_rc`" -eq 0 ]; then mkdir -p /etc/upstart && printf '%s' '$upB64' | base64 -d > /etc/upstart/ha-dashboard.conf && chmod 644 /etc/upstart/ha-dashboard.conf || upstart_rc=`$?; fi")
    $lines.Add("/usr/sbin/mntroot ro >/dev/null 2>&1 || true")
    $lines.Add("set -e")
    $lines.Add("if [ `"`$upstart_rc`" -ne 0 ]; then echo `"Upstart install failed (`$upstart_rc)`" >&2; exit `"`$upstart_rc`"; fi")
    $lines.Add("mount | grep ' on / '")
}

if ($RestartTouch) {
    $lines.Add("QUIET_STATUS=1 /bin/sh `"$RemoteExtDir/bin/dashboard.sh`" stop || true")
    $lines.Add("/bin/sh `"$RemoteExtDir/bin/dashboard.sh`" touch")
}

$lines.Add("ls -laR `"$RemoteExtDir`"")

Write-Host "Deploying $($files.Count) files to $RemoteExtDir on ${KindleHost}:${Port} (HA_TOKEN injected=$([bool]$haToken), Upstart=$InstallUpstart, Restart=$RestartTouch)..."
$remoteScript = ($lines -join "`n") + "`n"
$remoteScript | ssh -o BatchMode=yes -o ConnectTimeout=8 -p $Port "$User@$KindleHost" "tr -d '\r' | sh"
if ($LASTEXITCODE -ne 0) {
    throw "SSH deploy failed with exit code $LASTEXITCODE"
}
