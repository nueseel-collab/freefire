# Board Coach — remove the background Maia bridge service.
#
#   powershell -ExecutionPolicy Bypass -File tools\uninstall-service.ps1

$ErrorActionPreference = 'SilentlyContinue'

$TaskName = 'Board Coach Maia Bridge'
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Vbs = Join-Path $Here 'bridge-hidden.vbs'

Stop-ScheduledTask -TaskName $TaskName
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Remove-Item $Vbs -Force

# Kill a bridge the task may have left behind (only the packaged one).
Get-CimInstance Win32_Process |
    Where-Object { $_.CommandLine -like '*maia-bridge.py*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

Write-Host "Removed '$TaskName'. Maia no longer starts on its own." -ForegroundColor Yellow
