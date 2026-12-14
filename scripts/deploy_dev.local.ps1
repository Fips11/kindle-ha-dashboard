<#
.SYNOPSIS
    Local (gitignored) end-to-end dev deploy script for Home Assistant + Kindle PW2.
.DESCRIPTION
    1) Rebuilds kindle_bundle.tar.gz
    2) Deploys custom_components/kindle_ha_dashboard to HA via deploy_ha_component.ps1
    3) Restarts Home Assistant Core (via HA REST API from .env)
    4) Deploys extensions/ha_dashboard to PW2 via install_ssh.ps1 -KeepConfig -RestartTouch
#>

[CmdletBinding()]
param(
    [switch]$SkipHa,
    [switch]$SkipRestart,
    [switch]$SkipKindle
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$EnvPath = Join-Path $ProjectRoot ".env"

$envMap = @{}
if (Test-Path $EnvPath) {
    foreach ($line in (Get-Content $EnvPath -Encoding UTF8)) {
        $t = $line.Trim()
        if (-not $t -or $t.StartsWith("#") -or -not $t.Contains("=")) { continue }
        $idx = $t.IndexOf("=")
        $envMap[$t.Substring(0, $idx).Trim()] = $t.Substring($idx + 1).Trim().Trim('"').Trim("'")
    }
}

Write-Host "==> 1/4 Building Kindle bundle..." -ForegroundColor Cyan
python (Join-Path $PSScriptRoot "build_bundle.py")
if ($LASTEXITCODE -ne 0) { throw "build_bundle.py failed" }

if (-not $SkipHa) {
    Write-Host "==> 2/4 Deploying HA custom component..." -ForegroundColor Cyan
    & (Join-Path $PSScriptRoot "deploy_ha_component.ps1")
    if ($LASTEXITCODE -ne 0) { throw "deploy_ha_component.ps1 failed" }

    if (-not $SkipRestart) {
        $haUrl = if ($envMap["HOMEASSISTANT_URL"]) { $envMap["HOMEASSISTANT_URL"] } elseif ($envMap["HA_URL"]) { $envMap["HA_URL"] } else { "" }
        $haUrl = $haUrl.TrimEnd("/")
        $haToken = if ($envMap["HOMEASSISTANT_TOKEN"]) { $envMap["HOMEASSISTANT_TOKEN"] } elseif ($envMap["HA_TOKEN"]) { $envMap["HA_TOKEN"] } else { "" }
        $haToken = $haToken.Trim()
        if ($haUrl -and $haToken) {
            Write-Host "==> 3/4 Restarting Home Assistant Core ($haUrl)..." -ForegroundColor Cyan
            try {
                Invoke-RestMethod -Method Post -Uri "$haUrl/api/services/homeassistant/restart" `
                    -Headers @{ Authorization = "Bearer $haToken"; "Content-Type" = "application/json" } `
                    -Body "{}" -TimeoutSec 15 | Out-Null
                Write-Host "    HA restart triggered." -ForegroundColor Green
            } catch {
                Write-Warning "HA restart API call failed: $($_.Exception.Message)"
            }
        } else {
            Write-Warning "HOMEASSISTANT_URL/TOKEN not found in .env — skipping HA restart."
        }
    }
}

if (-not $SkipKindle) {
    Write-Host "==> 4/4 Deploying PW2 extension (-KeepConfig -RestartTouch)..." -ForegroundColor Cyan
    & (Join-Path $PSScriptRoot "install_ssh.ps1") -KeepConfig -RestartTouch
    if ($LASTEXITCODE -ne 0) { throw "install_ssh.ps1 failed" }
}

Write-Host "==> Dev deploy complete." -ForegroundColor Green
