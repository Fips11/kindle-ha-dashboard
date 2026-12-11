<#
.SYNOPSIS
    Deploys custom_components\kindle_ha_dashboard to Home Assistant via OpenSSH add-on.
.DESCRIPTION
    Transfers all files with UNIX LF via Base64 into /config/custom_components/kindle_ha_dashboard
    (or /homeassistant/custom_components/kindle_ha_dashboard if /config does not exist).
#>

[CmdletBinding()]
param(
    [string]$HaHost = "192.168.178.204",
    [int]$Port = 22,
    [string]$User = "fips"
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$LocalCompDir = Join-Path $ProjectRoot "custom_components\kindle_ha_dashboard"

if (-not (Test-Path $LocalCompDir)) {
    throw "Custom component directory not found: $LocalCompDir"
}

$files = Get-ChildItem -Path $LocalCompDir -Recurse -File | Where-Object {
    $_.FullName -notmatch "\\__pycache__(\\|$)" -and $_.Extension -notmatch "^\.(pyc|pyo)$"
}

$lines = New-Object System.Collections.Generic.List[string]
$lines.Add("set -e")
$lines.Add("if [ -d /config ]; then BASE=/config; elif [ -d /homeassistant ]; then BASE=/homeassistant; else echo 'No HA config dir found' >&2; exit 1; fi")
$lines.Add('TARGET="$BASE/custom_components/kindle_ha_dashboard"')
$lines.Add('mkdir -p "$TARGET/translations"')

foreach ($f in $files) {
    $rel = $f.FullName.Substring($LocalCompDir.Length + 1).Replace("\", "/")
    $raw = [System.IO.File]::ReadAllText($f.FullName, [System.Text.Encoding]::UTF8)
    $lf = $raw -replace "`r`n", "`n"
    $b64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($lf))
    $relParent = if ($rel.Contains("/")) { "/" + $rel.Substring(0, $rel.LastIndexOf("/")) } else { "" }
    $lines.Add("mkdir -p `"`$TARGET$relParent`" && printf '%s' '$b64' | base64 -d > `"`$TARGET/$rel`"")
}

$lines.Add('ls -laR "$TARGET"')

Write-Host "Deploying $($files.Count) component files to ${User}@${HaHost}:${Port}..."
$remoteScript = ($lines -join "`n") + "`n"
$remoteScript | ssh -o BatchMode=yes -o ConnectTimeout=8 -c aes256-ctr -m hmac-sha2-256-etm@openssh.com -p $Port "$User@$HaHost" "tr -d '\r' | sudo sh"
if ($LASTEXITCODE -ne 0) {
    throw "SSH deploy failed with exit code $LASTEXITCODE"
}
