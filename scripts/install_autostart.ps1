<#
  Автозапуск сервера сбора и https-туннеля в Windows.

  Создаёт задачу «ContactHarvester», которая при входе в систему запускает
  scripts/supervisor.py. Супервизор держит сервер и туннель живыми, сам
  перезапускает их при падении и обновляет кнопку меню бота.

  Запуск (обычная PowerShell, права администратора не нужны):

      powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1

  Удаление:

      powershell -ExecutionPolicy Bypass -File scripts\uninstall_autostart.ps1
#>

$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $PSScriptRoot
$TaskName = 'ContactHarvester'
$Python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $Python) {
    $Python = (Get-Command python3 -ErrorAction SilentlyContinue).Source
}
if (-not $Python) {
    throw 'python не найден в PATH'
}

$Script = Join-Path $Root 'scripts\supervisor.py'
if (-not (Test-Path $Script)) {
    throw "не найден $Script"
}

$Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($Existing) {
    Write-Output "задача «$TaskName» уже есть — пересоздаю"
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
}

$Action = New-ScheduledTaskAction -Execute $Python -Argument "-u `"$Script`"" -WorkingDirectory $Root
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
# Небольшая пауза: к моменту входа сеть обычно уже поднята.
$Trigger.Delay = 'PT30S'
$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger `
    -Principal $Principal -Settings $Settings `
    -Description 'Сервер сбора контактов: serve_miniapp.py + https-туннель cloudflared' | Out-Null

Write-Output "задача «$TaskName» создана"
Write-Output "  python:  $Python"
Write-Output "  скрипт: $Script"
Write-Output "  запуск: при входе в систему, пауза 30 секунд"
Write-Output ''
Write-Output 'Проверка состояния:'
Write-Output '  python scripts\supervisor.py --status'
Write-Output 'Журнал:'
Write-Output '  data\supervisor.log'
