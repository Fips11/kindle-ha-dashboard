<#
.SYNOPSIS
    Installs, uninstalls, or checks Upstart autostart on the Kindle after installation (Windows).
#>

[CmdletBinding()]
param(
    [string]$KindleHost = "",
    [int]$Port = 0,
    [string]$User = "",
    [ValidateSet("install", "uninstall", "status")]
    [string]$Action = "install"
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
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

if (-not $KindleHost) { $KindleHost = $repoEnv["KINDLE_HOST"] }
if (-not $KindleHost) {
    throw "Bitte -KindleHost <IP/Hostname> angeben oder KINDLE_HOST in .env hinterlegen."
}
if ($Port -le 0) {
    $Port = if ($repoEnv["KINDLE_PORT"] -match "^\d+$") { [int]$repoEnv["KINDLE_PORT"] } else { 22 }
}
if (-not $User) {
    $User = if ($repoEnv["KINDLE_USER"]) { $repoEnv["KINDLE_USER"] } else { "root" }
}

$remoteCmd = "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin; /bin/sh /mnt/us/extensions/ha_dashboard/bin/install_autostart.sh $Action"
Write-Host "Running autostart '$Action' on ${User}@${KindleHost}:${Port}..."
ssh -o BatchMode=yes -o ConnectTimeout=8 -p $Port "$User@$KindleHost" $remoteCmd
if ($LASTEXITCODE -ne 0) {
    throw "Remote autostart command failed with exit code $LASTEXITCODE"
}
