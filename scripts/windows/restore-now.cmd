@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0..\.."
set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -u -m ymexport restore --apply --force-retry
if %errorlevel% equ 0 (
    if exist "reports\missing-tracks.html" start "" "reports\missing-tracks.html"
)
echo.
pause
