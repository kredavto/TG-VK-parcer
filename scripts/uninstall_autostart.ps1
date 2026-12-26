<#
  Удаление задачи автозапуска «ContactHarvester».

      powershell -ExecutionPolicy Bypass -File scripts\uninstall_autostart.ps1
#>

$ErrorActionPreference = 'Stop'

$TaskName = 'ContactHarvester'
$Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $Existing) {
    Write-Output "задача «$TaskName» не найдена"
    exit 0
}

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Output "задача «$TaskName» удалена"

$Root = Split-Path -Parent $PSScriptRoot
$Python = (Get-Command python -ErrorAction SilentlyContinue).Source
if ($Python) {
    Write-Output 'останавливаю супервизор...'
    & $Python (Join-Path $Root 'scripts\supervisor.py') --stop
}
