#Requires -Version 5.1
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$WindowsDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ScriptsDir = Split-Path -Parent $WindowsDir
$ProjectDir = Split-Path -Parent $ScriptsDir
$TaskName = "YandexMusicVaultBot"

function Find-PythonW {
    $venvPyW = Join-Path $ProjectDir ".venv\Scripts\pythonw.exe"
    if (Test-Path $venvPyW) { return $venvPyW }
    $cmdPyW = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmdPyW -and (Test-Path $cmdPyW.Source)) { return $cmdPyW.Source }
    $cmdPy = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmdPy) {
        $sibling = Join-Path (Split-Path -Parent $cmdPy.Source) "pythonw.exe"
        if (Test-Path $sibling) { return $sibling }
    }
    throw "Не найден pythonw.exe. Установи Python 3.11+ с python.org."
}

$PythonW = Find-PythonW
$Action = New-ScheduledTaskAction `
    -Execute $PythonW `
    -Argument "-X utf8 -u -m ymexport.telegram_notify --bot --quiet" `
    -WorkingDirectory $ProjectDir

$LogonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$LogonTrigger.Delay = "PT1M"

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -Hidden

$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $LogonTrigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description "Фоновый Telegram-бот Vault для управления кнопками без окон." `
    -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName
Write-Host "Фоновый Telegram-бот '$TaskName' запущен и добавлен в автозапуск Windows." -ForegroundColor Green
