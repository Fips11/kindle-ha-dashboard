<#
.SYNOPSIS
    Deploys custom_components\kindle_ha_dashboard to Home Assistant via OpenSSH add-on.
.DESCRIPTION
    Transfers all files with UNIX LF via Base64 into /config/custom_components/kindle_ha_dashboard
    (or /homeassistant/custom_components/kindle_ha_dashboard if /config does not exist).
    Reads HA_SSH_HOST, HA_SSH_PORT, and HA_SSH_USER from .env if not passed on CLI.
#>

[CmdletBinding()]
param(
    [string]$HaHost = "",
    [int]$Port = 0,
    [string]$User = ""
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$LocalCompDir = Join-Path $ProjectRoot "custom_components\kindle_ha_dashboard"

if (-not (Test-Path $LocalCompDir)) {
    throw "Custom component directory not found: $LocalCompDir"
}

$repoEnvPath = Join-Path $ProjectRoot ".env"
$repoEnv = @{}
if (Test-Path $repoEnvPath) {
    foreach ($line in (Get-Content $repoEnvPath -Encoding UTF8)) {
        $t = $line.Trim()
        if (-not $t -or $t.StartsWith("#") -or -not $t.Contains("=")) { continue }
        $idx = $t.IndexOf("=")
        $repoEnv[$t.Substring(0, $idx).Trim()] = $t.Substring($idx + 1).Trim().Trim('"').Trim("'")
    }
}

if (-not $HaHost) { $HaHost = $repoEnv["HA_SSH_HOST"] }
if (-not $HaHost) {
    throw "Please specify -HaHost <HA-IP/Hostname> or set HA_SSH_HOST in .env."
}
if ($Port -le 0) {
    $Port = if ($repoEnv["HA_SSH_PORT"] -match "^\d+$") { [int]$repoEnv["HA_SSH_PORT"] } else { 22 }
}
if (-not $User) {
    $User = if ($repoEnv["HA_SSH_USER"]) { $repoEnv["HA_SSH_USER"] } else { "root" }
}

$files = Get-ChildItem -Path $LocalCompDir -Recurse -File | Where-Object {
    $_.FullName -notmatch "\\__pycache__(\\|$)" -and $_.Extension -notmatch "^\.(pyc|pyo)$"
}

$lines = New-Object System.Collections.Generic.List[string]
$lines.Add("set -e")
$lines.Add("if [ -d /config ]; then BASE=/config; elif [ -d /homeassistant ]; then BASE=/homeassistant; else echo 'No HA config dir found' >&2; exit 1; fi")
$lines.Add('TARGET="$BASE/custom_components/kindle_ha_dashboard"')
$lines.Add('mkdir -p "$TARGET/translations"')

$textExts = @(".py", ".json", ".txt", ".yaml", ".yml", ".md", ".js")
foreach ($f in $files) {
    $rel = $f.FullName.Substring($LocalCompDir.Length + 1).Replace("\", "/")
    if ($textExts -contains $f.Extension.ToLowerInvariant()) {
        $raw = [System.IO.File]::ReadAllText($f.FullName, [System.Text.Encoding]::UTF8)
        $lf = $raw -replace "`r`n", "`n"
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($lf)
    } else {
        $bytes = [System.IO.File]::ReadAllBytes($f.FullName)
    }
    $b64 = [Convert]::ToBase64String($bytes)
    $b64Wrapped = [regex]::Replace($b64, ".{1,76}", "`$&`n").TrimEnd("`n")
    $relParent = if ($rel.Contains("/")) { "/" + $rel.Substring(0, $rel.LastIndexOf("/")) } else { "" }
    $lines.Add("mkdir -p `"`$TARGET$relParent`"")
    $lines.Add("base64 -d <<'__HA_B64_EOF__' > `"`$TARGET/$rel`"")
    $lines.Add($b64Wrapped)
    $lines.Add("__HA_B64_EOF__")
}

$lines.Add('ls -laR "$TARGET"')

Write-Host "Deploying $($files.Count) component files to ${User}@${HaHost}:${Port}..."
$remoteScript = ($lines -join "`n") + "`n"
$remoteScript | ssh -o BatchMode=yes -o ConnectTimeout=8 -c aes256-ctr -m hmac-sha2-256-etm@openssh.com -p $Port "$User@$HaHost" "tr -d '\r' | sudo sh"
if ($LASTEXITCODE -ne 0) {
    throw "SSH deploy failed with exit code $LASTEXITCODE"
}
