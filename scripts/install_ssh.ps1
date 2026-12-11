<#
.SYNOPSIS
    Installs or updates the ha_dashboard KUAL extension on a Kindle via SSH.
.DESCRIPTION
    Transfers extensions\ha_dashboard\ via Windows OpenSSH using Base64 with UNIX LF
    normalization. Reads connection settings & HOMEASSISTANT_URL/TOKEN from local .env
    (or -EnvFile / CLI parameters) and injects secrets ONLY into the remote config.sh.
#>

[CmdletBinding()]
param(
    [string]$KindleHost = "",
    [int]$Port = 0,
    [string]$User = "",
    [string]$EnvFile = "",
    [string]$HaUrl = "",
    [string]$HaToken = "",
    [string]$DashboardPath = "",
    [switch]$InstallUpstart,
    [switch]$RestartTouch,
    [switch]$KeepConfig
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$LocalExtDir = Join-Path $ProjectRoot "extensions\ha_dashboard"
$RemoteExtDir = "/mnt/us/extensions/ha_dashboard"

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

$repoEnvPath = Join-Path $ProjectRoot ".env"
$repoEnv = Read-DotEnvFile $repoEnvPath

if (-not $KindleHost) { $KindleHost = $repoEnv["KINDLE_HOST"] }
if (-not $KindleHost) {
    throw "Please specify -KindleHost <IP/Hostname> or set KINDLE_HOST in .env."
}
if ($Port -le 0) {
    $Port = if ($repoEnv["KINDLE_PORT"] -match "^\d+$") { [int]$repoEnv["KINDLE_PORT"] } else { 22 }
}
if (-not $User) {
    $User = if ($repoEnv["KINDLE_USER"]) { $repoEnv["KINDLE_USER"] } else { "root" }
}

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
if ($DashboardPath -and ($DashboardPath -notmatch "^[A-Za-z0-9_-]{1,64}$")) {
    throw "Invalid -DashboardPath (allowed: 1-64 chars A-Z, a-z, 0-9, _, -)."
}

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

    if ($rel -eq "config.sh" -and $KeepConfig) {
        continue
    }
    if ($rel -eq "config.sh") {
        if ($resolvedUrl) {
            $safeUrl = $resolvedUrl.Replace('"', '').Replace('$', '').Replace('`', '')
            $lf = [regex]::Replace($lf, '(?m)^HA_URL=.*$', "HA_URL=`"$safeUrl`"")
            $lf = [regex]::Replace($lf, '(?m)^HA_PROBE_URL=.*$', "HA_PROBE_URL=`"$safeUrl/`"")
        }
        if ($resolvedToken) {
            $safeTok = $resolvedToken.Replace("'", "")
            $lf = [regex]::Replace($lf, '(?m)^HA_TOKEN=.*$', "HA_TOKEN='$safeTok'")
        }
        if ($DashboardPath) {
            $lf = [regex]::Replace($lf, '(?m)^HA_DASHBOARD_PATH=.*$', "HA_DASHBOARD_PATH=`"$DashboardPath`"")
        }
    }

    $b64 = [Convert]::ToBase64String($utf8NoBom.GetBytes($lf), [System.Base64FormattingOptions]::InsertLineBreaks)
    $b64 = $b64 -replace "`r`n", "`n"
    $lines.Add("mkdir -p `"$remoteParent`"")
    $lines.Add("base64 -d <<'__KINDLE_B64_EOF__' > `"$remotePath`"")
    $lines.Add($b64)
    $lines.Add("__KINDLE_B64_EOF__")
}

$lines.Add("chmod +x `"$RemoteExtDir/bin/`"*.sh `"$RemoteExtDir/bin/`"*.py")

if ($InstallUpstart) {
    $lines.Add("/bin/sh `"$RemoteExtDir/bin/install_autostart.sh`" install </dev/null")
}

if ($RestartTouch) {
    $lines.Add("QUIET_STATUS=1 /bin/sh `"$RemoteExtDir/bin/dashboard.sh`" stop </dev/null || true")
    $lines.Add("/bin/sh `"$RemoteExtDir/bin/dashboard.sh`" touch </dev/null")
}

$lines.Add("ls -laR `"$RemoteExtDir`"")

Write-Host "Installing $($files.Count) files to $RemoteExtDir on ${KindleHost}:${Port} (HA_TOKEN injected=$([bool]$resolvedToken), Upstart=$InstallUpstart, Restart=$RestartTouch)..."
$remoteScript = ($lines -join "`n") + "`n"
$remoteScript | ssh -o BatchMode=yes -o ConnectTimeout=8 -p $Port "$User@$KindleHost" "tr -d '\r' | sh"
if ($LASTEXITCODE -ne 0) {
    throw "SSH install failed with exit code $LASTEXITCODE"
}
