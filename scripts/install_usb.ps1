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
    [string]$EnvFile = "",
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

function Read-DotEnvFile([string]$Path) {
    $map = @{}
    if ($Path -and (Test-Path $Path)) {
        foreach ($line in (Get-Content $Path -Encoding UTF8)) {
            $t = $line.Trim()
            if (-not $t -or $t.StartsWith("#") -or -not $t.Contains("=")) { continue }
            $idx = $t.IndexOf("=")
            $k = $t.Substring(0, $idx).Trim()
            $v = $t.Substring($idx + 1).Trim().Trim('"').Trim("'")
            $map[$k] = $v
        }
    }
    return $map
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

$repoEnvPath = Join-Path $ProjectRoot ".env"
$repoEnv = Read-DotEnvFile $repoEnvPath
if (-not $PSBoundParameters.ContainsKey("EnvFile")) {
    if ($repoEnv["HA_ENV_FILE"]) {
        $EnvFile = $repoEnv["HA_ENV_FILE"]
    } elseif (Test-Path $repoEnvPath) {
        $EnvFile = $repoEnvPath
    }
}

$haEnv = Read-DotEnvFile $EnvFile
$resolvedUrl = if ($haEnv["HOMEASSISTANT_URL"]) { $haEnv["HOMEASSISTANT_URL"].TrimEnd("/") } elseif ($repoEnv["HOMEASSISTANT_URL"]) { $repoEnv["HOMEASSISTANT_URL"].TrimEnd("/") } else { "" }
$resolvedToken = if ($haEnv["HOMEASSISTANT_TOKEN"]) { $haEnv["HOMEASSISTANT_TOKEN"] } elseif ($repoEnv["HOMEASSISTANT_TOKEN"]) { $repoEnv["HOMEASSISTANT_TOKEN"] } else { "" }

if ($HaUrl) { $resolvedUrl = $HaUrl.Trim().TrimEnd("/") }
if ($HaToken) { $resolvedToken = $HaToken.Trim() }

if (-not $resolvedUrl -and -not $NonInteractive) {
    $resolvedUrl = (Read-Host "Home Assistant URL (z. B. http://homeassistant.local:8123)").Trim().TrimEnd("/")
}
if (-not $resolvedToken -and -not $NonInteractive) {
    $resolvedToken = (Read-Host "Home Assistant Long-Lived Access Token").Trim()
}
if ($DashboardPath -and ($DashboardPath -notmatch "^[A-Za-z0-9_-]{1,64}$")) {
    throw "Ungültiger -DashboardPath (erlaubt: 1-64 Zeichen A-Z, a-z, 0-9, _, -)."
}

$destExtDir = Join-Path $targetRoot "extensions\ha_dashboard"
New-Item -ItemType Directory -Path (Join-Path $destExtDir "bin") -Force | Out-Null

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
            $safeUrl = $resolvedUrl.Replace('"', '').Replace('$', '').Replace('`', '')
            $lf = [regex]::Replace($lf, '(?m)^HA_URL=.*$', "HA_URL=`"$safeUrl`"")
            $lf = [regex]::Replace($lf, '(?m)^HA_PROBE_URL=.*$', "HA_PROBE_URL=`"$safeUrl/`"")
        }
        if ($resolvedToken) {
            $safeTok = $resolvedToken.Replace('"', '').Replace('$', '').Replace('`', '')
            $lf = [regex]::Replace($lf, '(?m)^HA_TOKEN=.*$', "HA_TOKEN=`"$safeTok`"")
        }
        if ($DashboardPath) {
            $lf = [regex]::Replace($lf, '(?m)^HA_DASHBOARD_PATH=.*$', "HA_DASHBOARD_PATH=`"$DashboardPath`"")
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
