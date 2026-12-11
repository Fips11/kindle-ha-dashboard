<#
.SYNOPSIS
    Backward-compatible deploy wrapper forwarding to scripts\install_ssh.ps1.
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
    [switch]$RestartTouch
)

& (Join-Path $PSScriptRoot "install_ssh.ps1") @PSBoundParameters
exit $LASTEXITCODE
