@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0..\.."
set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -u -m ymexport update
if %errorlevel% equ 0 (
    if exist "reports\catalog.html" start "" "reports\catalog.html"
)
echo.
pause
