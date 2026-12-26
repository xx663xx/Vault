@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0..\.."
set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -u -m ymexport restore --disable-auto
if %errorlevel% equ 0 (
    echo.
    echo Автовосстановление в реальные плейлисты ВЫКЛЮЧЕНО.
)
echo.
pause
