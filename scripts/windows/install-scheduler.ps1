#Requires -Version 5.1
param(
    [int]$LocalHour = -1,
    [int]$LocalMinute = -1
)
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$WindowsDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ScriptsDir = Split-Path -Parent $WindowsDir
$ProjectDir = Split-Path -Parent $ScriptsDir
$TaskName = "YandexMusicVault"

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
    $pyLauncher = Get-Command pyw.exe -ErrorAction SilentlyContinue
    if ($pyLauncher -and (Test-Path $pyLauncher.Source)) { return $pyLauncher.Source }
    $localPy = Get-ChildItem -Path "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe" -ErrorAction SilentlyContinue |
        Sort-Object FullName -Descending | Select-Object -First 1
    if ($localPy) { return $localPy.FullName }
    throw "Не найден pythonw.exe. Установи Python 3.11+ с python.org (с галочкой Add Python to PATH)."
}

$PythonW = Find-PythonW
$Python = Join-Path (Split-Path -Parent $PythonW) "python.exe"
if (-not (Test-Path $Python)) {
    $pySibling = Join-Path (Split-Path -Parent $PythonW) "py.exe"
    if (Test-Path $pySibling) { $Python = $pySibling }
}
Write-Host "Найден Python (без окон): $PythonW"

$Hour = 18
$Minute = 0
$TzName = ""
$ConfigPath = Join-Path $ProjectDir "data\monitoring\restore-config.json"
if (Test-Path $ConfigPath) {
    try {
        $cfg = Get-Content -Raw -Encoding UTF8 $ConfigPath | ConvertFrom-Json
        if ($null -ne $cfg.schedule_hour) { $Hour = [int]$cfg.schedule_hour }
        if ($null -ne $cfg.schedule_minute) { $Minute = [int]$cfg.schedule_minute }
        if ($null -ne $cfg.timezone) { $TzName = [string]$cfg.timezone }
    } catch {}
}

$TriggerHour = $Hour
$TriggerMinute = $Minute
if ($LocalHour -ge 0 -and $LocalHour -le 23 -and $LocalMinute -ge 0 -and $LocalMinute -le 59) {
    $TriggerHour = $LocalHour
    $TriggerMinute = $LocalMinute
} elseif ($TzName -and (Test-Path $Python)) {
    try {
        $conv = & $Python -c "import sys; sys.path.insert(0, sys.argv[1]); from ymexport.os_scheduler import convert_schedule_to_local_time; h, m = convert_schedule_to_local_time(int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]); print(f'{h}:{m}')" $ProjectDir $Hour $Minute $TzName 2>$null
        if ($LASTEXITCODE -eq 0 -and $conv -match '^(\d{1,2}):(\d{1,2})$') {
            $TriggerHour = [int]$Matches[1]
            $TriggerMinute = [int]$Matches[2]
        }
    } catch {}
}

if (Test-Path $Python) {
    & $Python -c "import yt_dlp, numpy, scipy, PIL" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Не все Python-зависимости установлены. Выполни в корне проекта:"
        Write-Host "  pip install -r requirements.txt" -ForegroundColor Yellow
    }
}
$ff = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
if (-not $ff -and -not (Test-Path (Join-Path $ProjectDir "bin\ffmpeg.exe"))) {
    Write-Warning "Не найден ffmpeg.exe. Установи его командой: winget install Gyan.FFmpeg (или положи в папку bin)."
}

$Action = New-ScheduledTaskAction `
    -Execute $PythonW `
    -Argument "-X utf8 -u -m ymexport.scheduler" `
    -WorkingDirectory $ProjectDir

$AtTime = (Get-Date -Hour $TriggerHour -Minute $TriggerMinute -Second 0)
$DailyTrigger = New-ScheduledTaskTrigger -Daily -At $AtTime
$DailyTrigger.Repetition = (New-ScheduledTaskTrigger -Once -At $AtTime -RepetitionInterval (New-TimeSpan -Hours 1) -RepetitionDuration (New-TimeSpan -Hours 23)).Repetition

$LogonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$LogonTrigger.Delay = "PT2M"

$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 35) `
    -Hidden

$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

if (Get-ScheduledTask -TaskName "YandexMusicAutoRestore" -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName "YandexMusicAutoRestore" -Confirm:$false
}

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger @($DailyTrigger, $LogonTrigger) `
    -Settings $Settings `
    -Principal $Principal `
    -Description "Тихий ежедневный мониторинг и восстановление треков Яндекс Музыки (без окон и трея)." `
    -Force | Out-Null

$TimeStr = "{0:D2}:{1:D2}" -f $Hour, $Minute
$LocalStr = "{0:D2}:{1:D2}" -f $TriggerHour, $TriggerMinute
$TzNote = if ($LocalStr -ne $TimeStr) { " (локально $LocalStr)" } else { "" }
Write-Host ""
Write-Host "Готово! Задача '$TaskName' зарегистрирована в Планировщике заданий Windows." -ForegroundColor Green
Write-Host "Расписание: ежедневно в $TimeStr$TzNote + автоподхват через 2 минуты после входа в Windows."
Write-Host "Чтобы включить автоматическую запись восстановленных треков в реальные плейлисты, открой Vault.cmd (пункт «Настройки») или выполни:"
Write-Host "  python -m ymexport restore --enable-auto" -ForegroundColor Yellow
