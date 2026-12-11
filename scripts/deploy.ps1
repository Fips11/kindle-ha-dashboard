<#
.SYNOPSIS
    Backward-compatible deploy wrapper forwarding to scripts\install_ssh.ps1.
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

& (Join-Path $PSScriptRoot "install_ssh.ps1") @PSBoundParameters
exit $LASTEXITCODE
