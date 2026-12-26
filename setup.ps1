#Requires -Version 5.1
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

Write-Host "=== Установка Vault (Windows) ===" -ForegroundColor Cyan

$SysPy = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $SysPy) {
    $SysPy = Get-Command py.exe -ErrorAction SilentlyContinue
}
if (-not $SysPy) {
    throw "Не найден Python. Установи Python 3.11+ с python.org (с галочкой Add Python to PATH)."
}

$VenvDir = Join-Path $Root ".venv"
if (-not (Test-Path $VenvDir)) {
    Write-Host "Создаю виртуальное окружение .venv..."
    if ($SysPy.Name -ieq "py.exe") {
        & $SysPy.Source -3 -m venv $VenvDir
    } else {
        & $SysPy.Source -m venv $VenvDir
    }
}

$Py = Join-Path $VenvDir "Scripts\python.exe"
Write-Host "Устанавливаю зависимости..."
& $Py -m pip install --upgrade pip | Out-Null
& $Py -m pip install -r (Join-Path $Root "requirements.txt")

if (-not (Get-Command ffmpeg.exe -ErrorAction SilentlyContinue) -and -not (Test-Path (Join-Path $Root "bin\ffmpeg.exe"))) {
    Write-Warning "Не найден ffmpeg.exe. Установи его командой: winget install Gyan.FFmpeg"
}

Write-Host ""
& $Py -u -m ymexport doctor

$TokenFile = Join-Path $Root ".local\yandex-token.json"
if (-not (Test-Path $TokenFile)) {
    Write-Host ""
    $ans = Read-Host "Войти в Яндекс Музыку прямо сейчас? [Д/н]"
    if ([string]::IsNullOrWhiteSpace($ans) -or $ans -match '^[ДдYy]') {
        & $Py -u -m ymexport login
    }
}

Write-Host ""
Write-Host "Установка завершена! Запускай Vault.cmd (или .venv\Scripts\python.exe -m ymexport)." -ForegroundColor Green
