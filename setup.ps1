#Requires -Version 5.1
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

Write-Host "=== Установка Vault (Windows) ===" -ForegroundColor Cyan

function Find-Python311 {
    $candidates = @()
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher -and (Test-Path $pyLauncher.Source)) {
        $candidates += ,@($pyLauncher.Source, @("-3"))
    }
    foreach ($cmdName in @("python.exe", "python3.exe")) {
        foreach ($cmd in (Get-Command $cmdName -All -ErrorAction SilentlyContinue)) {
            if ($cmd.Source -and ($cmd.Source -notmatch '\\WindowsApps\\python3?\.exe$') -and (Test-Path $cmd.Source)) {
                $candidates += ,@($cmd.Source, @())
            }
        }
    }
    foreach ($cand in $candidates) {
        $exe = $cand[0]
        $prefix = $cand[1]
        try {
            & $exe @prefix -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) {
                return $cand
            }
        } catch {}
    }
    return $null
}

$SysPyInfo = Find-Python311
if (-not $SysPyInfo) {
    throw "Не найден Python 3.11+. Установи Python 3.11+ с python.org (с галочкой Add Python to PATH)."
}
$SysPyExe = $SysPyInfo[0]
$SysPyArgs = $SysPyInfo[1]

$VenvDir = Join-Path $Root ".venv"
if (-not (Test-Path $VenvDir)) {
    Write-Host "Создаю виртуальное окружение .venv..."
    & $SysPyExe @SysPyArgs -m venv $VenvDir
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
