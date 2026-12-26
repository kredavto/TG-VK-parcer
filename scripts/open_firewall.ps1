# Открывает порт сервера сбора (TCP 8899) для входящих подключений из локальной сети.
#
# Зачем: после запуска сервера Windows создаёт правило «python.exe — блокировать
# входящие подключения» (если в запросе брандмауэра выбрать «Отмена»).
# Правило «Блокировать» сильнее правил «Разрешить», поэтому телефон не достучится
# до сервера, пока оно активно.
#
# Запуск от имени администратора:
#   powershell -ExecutionPolicy Bypass -File scripts/open_firewall.ps1
#
# Откат: включить правила обратно — Enable-NetFirewallRule -DisplayName "python.exe"

$ErrorActionPreference = 'Stop'

$logPath = Join-Path (Split-Path -Parent $PSScriptRoot) 'data\firewall.log'
try {
    $python = (Get-Command python -ErrorAction SilentlyContinue).Source
    if (-not $python) {
        $python = 'C:\Users\Offic\AppData\Local\Programs\Python\Python312\python.exe'
    }
    if (-not (Test-Path $python)) {
        throw "Не найден python.exe — укажите путь вручную."
    }

    $ruleName = 'Contact Harvester server (python, TCP 8899, LAN)'

    Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue |
        Remove-NetFirewallRule -ErrorAction SilentlyContinue

    New-NetFirewallRule -DisplayName $ruleName `
        -Direction Inbound `
        -Program $python `
        -Protocol TCP `
        -LocalPort 8899 `
        -Action Allow `
        -Profile Private | Out-Null

    # Правила «блокировать» для python.exe отключаем: пока они активны,
    # разрешающее правило выше всё равно не сработает.
    $blocked = @(Get-NetFirewallRule -DisplayName 'python.exe' -ErrorAction SilentlyContinue |
        Where-Object { $_.Action -eq 'Block' })
    foreach ($rule in $blocked) {
        Disable-NetFirewallRule -DisplayName $rule.DisplayName -ErrorAction SilentlyContinue
    }

    $lines = @(
        "Правило:",
        (Get-NetFirewallRule -DisplayName $ruleName |
            Select-Object DisplayName, Action, Profile, Enabled | Format-List | Out-String)
        "Отключены блокирующие правила: " +
            (($blocked | ForEach-Object { $_.DisplayName }) -join ', ')
    )
    $lines | Out-File -FilePath $logPath -Encoding utf8
    Write-Host "Готово: порт 8899 открыт для локальной сети."
    Write-Host ($lines -join "`n")
}
catch {
    $message = "ОШИБКА: $($_.Exception.Message)"
    $message | Out-File -FilePath $logPath -Encoding utf8
    Write-Host $message
    exit 1
}
