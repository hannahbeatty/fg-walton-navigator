# Register Bonsai to start automatically when this Windows PC boots (runs as SYSTEM,
# no login needed) and open the firewall port for the ship LAN.
# Run in an *Administrator* PowerShell:   powershell -ExecutionPolicy Bypass -File deploy\install_windows_autostart.ps1
# With nav_source = "udp", also let the nav feed in:   ... -File deploy\install_windows_autostart.ps1 -UdpPort 10110
param([int]$Port = 7860, [int]$UdpPort = 0)

$root = Split-Path -Parent $PSScriptRoot
$bat = Join-Path $root "run_bonsai.bat"

$action  = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$bat`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "Bonsai" -Action $action -Trigger $trigger -Settings $settings `
    -User "SYSTEM" -RunLevel Highest -Force | Out-Null
Write-Host "Scheduled task 'Bonsai' registered (starts at boot)."

if (-not (Get-NetFirewallRule -DisplayName "Bonsai $Port" -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName "Bonsai $Port" -Direction Inbound -Protocol TCP -LocalPort $Port `
        -Action Allow -Profile Any | Out-Null
    Write-Host "Firewall: inbound TCP $Port allowed."
}
if ($UdpPort -gt 0 -and -not (Get-NetFirewallRule -DisplayName "Bonsai NMEA UDP $UdpPort" -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName "Bonsai NMEA UDP $UdpPort" -Direction Inbound -Protocol UDP -LocalPort $UdpPort `
        -Action Allow -Profile Any | Out-Null
    Write-Host "Firewall: inbound UDP $UdpPort (NMEA nav feed) allowed."
}
Write-Host "Start now with:  Start-ScheduledTask -TaskName Bonsai"
Write-Host "Remove with:     Unregister-ScheduledTask -TaskName Bonsai"
