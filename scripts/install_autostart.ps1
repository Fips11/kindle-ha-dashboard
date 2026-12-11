<#
.SYNOPSIS
    Installs, uninstalls, or checks Upstart autostart on the Kindle after installation (Windows).
#>

[CmdletBinding()]
param(
    [string]$KindleHost = "192.168.178.58",
    [int]$Port = 22,
    [string]$User = "root",
    [ValidateSet("install", "uninstall", "status")]
    [string]$Action = "install"
)

$ErrorActionPreference = "Stop"

$remoteCmd = "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin; /bin/sh /mnt/us/extensions/ha_dashboard/bin/install_autostart.sh $Action"
Write-Host "Running autostart '$Action' on ${User}@${KindleHost}:${Port}..."
ssh -o BatchMode=yes -o ConnectTimeout=8 -p $Port "$User@$KindleHost" $remoteCmd
if ($LASTEXITCODE -ne 0) {
    throw "Remote autostart command failed with exit code $LASTEXITCODE"
}
