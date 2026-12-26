"""Cross-platform background scheduler installer (macOS launchd, Windows Task Scheduler, Linux cron)."""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

from .paths import CONFIG_FILE, PROJECT_ROOT
from .pipeline import load_restore_config
from .platform_utils import IS_WINDOWS

MACOS_LABEL = "com.ymvault.monitor"
MACOS_BOT_LABEL = "com.ymvault.telegram-bot"
LEGACY_MACOS_LABEL = "ru.local.yandex-music-monitor"


def _preferred_python(project_root: Path = PROJECT_ROOT) -> str:
    venv_py = project_root / (".venv/Scripts/python.exe" if IS_WINDOWS else ".venv/bin/python")
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable


def install_scheduler(project_root: Path = PROJECT_ROOT) -> tuple[bool, str]:
    cfg = load_restore_config(project_root / "data" / "monitoring" / "restore-config.json")
    hour = max(0, min(23, int(cfg.get("schedule_hour", 18))))
    minute = max(0, min(59, int(cfg.get("schedule_minute", 0))))
    tz_name = str(cfg.get("timezone") or "").strip()

    if sys.platform == "darwin":
        py_exe = _preferred_python(project_root)
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        log_dir = Path.home() / "Library" / "Logs" / "YandexMusicVault"
        agents_dir.mkdir(parents=True, exist_ok=True)
        log_dir.mkdir(parents=True, exist_ok=True)
        plist_path = agents_dir / f"{MACOS_LABEL}.plist"
        env_vars = {
            "PYTHONUTF8": "1",
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        }
        if tz_name:
            env_vars["TZ"] = tz_name
        payload = {
            "Label": MACOS_LABEL,
            "ProgramArguments": [py_exe, "-u", "-m", "ymexport.scheduler"],
            "WorkingDirectory": str(project_root),
            "EnvironmentVariables": env_vars,
            "RunAtLoad": True,
            "StartCalendarInterval": {"Hour": hour, "Minute": minute},
            "StartInterval": 3600,
            "LowPriorityIO": True,
            "Nice": 10,
            "ProcessType": "Background",
            "StandardOutPath": str(log_dir / "launchd.log"),
            "StandardErrorPath": str(log_dir / "launchd-error.log"),
        }
        plist_path.write_bytes(plistlib.dumps(payload))
        os.chmod(plist_path, 0o600)
        uid = str(os.getuid())
        subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist_path)], check=False, capture_output=True)
        legacy = agents_dir / f"{LEGACY_MACOS_LABEL}.plist"
        if legacy.is_file():
            subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(legacy)], check=False, capture_output=True)
            legacy.unlink(missing_ok=True)
        res = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], capture_output=True, text=True)
        if res.returncode == 0:
            return True, f"Фоновое расписание macOS установлено ({MACOS_LABEL}, ежедневно в {hour:02d}:{minute:02d} + почасовой подхват)."
        return False, f"Не удалось загрузить LaunchAgent: {(res.stderr or res.stdout).strip()}"

    if IS_WINDOWS:
        ps1 = project_root / "scripts" / "windows" / "install-scheduler.ps1"
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1)],
            check=False,
        )
        if res.returncode == 0:
            return True, f"Задача YandexMusicVault установлена в Планировщике заданий Windows ({hour:02d}:{minute:02d})."
        return False, "Не удалось установить задачу в Планировщике заданий Windows."

    py_exe = _preferred_python(project_root)
    cron_line = f"0 * * * * cd {project_root} && {py_exe} -u -m ymexport.scheduler"
    return True, f"Для Linux добавь эту строку в crontab -e:\n  {cron_line}"


def uninstall_scheduler(project_root: Path = PROJECT_ROOT) -> tuple[bool, str]:
    if sys.platform == "darwin":
        uid = str(os.getuid())
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        removed = []
        for label in (MACOS_LABEL, LEGACY_MACOS_LABEL):
            plist = agents_dir / f"{label}.plist"
            if plist.is_file():
                subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist)], check=False, capture_output=True)
                plist.unlink(missing_ok=True)
                removed.append(label)
        if removed:
            return True, "Удалено расписание macOS: " + ", ".join(removed)
        return True, "Активного расписания macOS не найдено."

    if IS_WINDOWS:
        ps1 = project_root / "scripts" / "windows" / "uninstall-scheduler.ps1"
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1)],
            check=False,
        )
        return res.returncode == 0, "Задача Windows удалена." if res.returncode == 0 else "Ошибка удаления задачи Windows."

    return True, "Для Linux удали строку ymexport.scheduler из crontab -e."


def is_scheduler_installed() -> bool:
    if sys.platform == "darwin":
        return (Path.home() / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist").is_file()
    if IS_WINDOWS:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "if (Get-ScheduledTask -TaskName 'YandexMusicVault' -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"],
            capture_output=True, check=False,
        )
        return res.returncode == 0
    return False


def sync_scheduler_if_installed(project_root: Path = PROJECT_ROOT) -> bool:
    """Re-register OS scheduler automatically after time/timezone change if it is already installed."""
    if not is_scheduler_installed():
        return False
    ok, _ = install_scheduler(project_root)
    return ok


def install_telegram_bot_service(project_root: Path = PROJECT_ROOT) -> tuple[bool, str]:
    """Install a lightweight background service so Telegram inline buttons respond 24/7."""
    if sys.platform == "darwin":
        py_exe = _preferred_python(project_root)
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        log_dir = Path.home() / "Library" / "Logs" / "YandexMusicVault"
        agents_dir.mkdir(parents=True, exist_ok=True)
        log_dir.mkdir(parents=True, exist_ok=True)
        plist_path = agents_dir / f"{MACOS_BOT_LABEL}.plist"
        payload = {
            "Label": MACOS_BOT_LABEL,
            "ProgramArguments": [py_exe, "-u", "-m", "ymexport.telegram_notify", "--bot", "--quiet"],
            "WorkingDirectory": str(project_root),
            "EnvironmentVariables": {
                "PYTHONUTF8": "1",
                "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            },
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 10,
            "LowPriorityIO": True,
            "Nice": 10,
            "ProcessType": "Background",
            "StandardOutPath": str(log_dir / "telegram-bot.log"),
            "StandardErrorPath": str(log_dir / "telegram-bot-error.log"),
        }
        plist_path.write_bytes(plistlib.dumps(payload))
        os.chmod(plist_path, 0o600)
        uid = str(os.getuid())
        subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist_path)], check=False, capture_output=True)
        res = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], capture_output=True, text=True)
        if res.returncode == 0:
            return True, f"Фоновый Telegram-бот запущен и добавлен в автозапуск macOS ({MACOS_BOT_LABEL})."
        return False, f"Не удалось запустить LaunchAgent бота: {(res.stderr or res.stdout).strip()}"

    if IS_WINDOWS:
        ps1 = project_root / "scripts" / "windows" / "install-bot-service.ps1"
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1)],
            check=False,
        )
        return (
            res.returncode == 0,
            "Фоновый Telegram-бот запущен и добавлен в автозапуск Windows (YandexMusicVaultBot)."
            if res.returncode == 0 else "Не удалось установить фоновый сервис Telegram-бота на Windows.",
        )

    py_exe = _preferred_python(project_root)
    return True, (
        "Для Linux запусти в systemd --user или screen/tmux:\n"
        f"  cd {project_root} && {py_exe} -u -m ymexport telegram --bot --quiet"
    )


def uninstall_telegram_bot_service(project_root: Path = PROJECT_ROOT) -> tuple[bool, str]:
    if sys.platform == "darwin":
        uid = str(os.getuid())
        plist = Path.home() / "Library" / "LaunchAgents" / f"{MACOS_BOT_LABEL}.plist"
        if plist.is_file():
            subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist)], check=False, capture_output=True)
            plist.unlink(missing_ok=True)
            return True, f"Фоновый Telegram-бот остановлен и удален из автозапуска ({MACOS_BOT_LABEL})."
        return True, "Фоновый сервис Telegram-бота не был установлен."

    if IS_WINDOWS:
        ps1 = project_root / "scripts" / "windows" / "uninstall-bot-service.ps1"
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1)],
            check=False,
        )
        return res.returncode == 0, "Фоновый Telegram-бот удален из Windows." if res.returncode == 0 else "Ошибка удаления."

    return True, "Останови запущенный процесс ymexport telegram --bot."
