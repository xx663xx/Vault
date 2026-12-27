"""Cross-platform background scheduler installer (macOS launchd, Windows Task Scheduler, Linux systemd --user)."""
from __future__ import annotations

import logging
import os
import plistlib
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .paths import CONFIG_FILE, PROJECT_ROOT, local_timezone
from .pipeline import load_restore_config
from .platform_utils import IS_WINDOWS, hidden_subprocess_kwargs

logger = logging.getLogger("ymexport.os_scheduler")
MACOS_LABEL = "com.ymvault.monitor"
MACOS_BOT_LABEL = "com.ymvault.telegram-bot"
LEGACY_MACOS_LABEL = "ru.local.yandex-music-monitor"
LINUX_MONITOR_UNIT = "ymvault-monitor"
LINUX_BOT_UNIT = "ymvault-bot"


def _preferred_python(project_root: Path = PROJECT_ROOT) -> str:
    venv_py = project_root / (".venv/Scripts/python.exe" if IS_WINDOWS else ".venv/bin/python")
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable


def convert_schedule_to_local_time(
    hour: int,
    minute: int,
    tz_name: str,
    *,
    reference_now: datetime | None = None,
    system_tz=None,
) -> tuple[int, int]:
    """Convert configured (hour, minute) in tz_name into the local OS timezone for launchd/systemd."""
    hour = max(0, min(23, int(hour)))
    minute = max(0, min(59, int(minute)))
    clean_tz = str(tz_name or "").strip()
    if not clean_tz:
        return hour, minute
    try:
        target_tz = ZoneInfo(clean_tz)
    except ZoneInfoNotFoundError:
        return hour, minute
    local_tz = system_tz or local_timezone()
    now_in_target = (reference_now or datetime.now(target_tz)).astimezone(target_tz)
    scheduled = now_in_target.replace(hour=hour, minute=minute, second=0, microsecond=0)
    in_local = scheduled.astimezone(local_tz)
    return in_local.hour, in_local.minute


def render_systemd_monitor_units(
    project_root: Path,
    hour: int,
    minute: int,
    tz_name: str = "",
) -> dict[str, str]:
    """Generate ready-to-use systemd --user service and timer units for Linux."""
    py_exe = _preferred_python(project_root)
    local_h, local_m = convert_schedule_to_local_time(hour, minute, tz_name)
    env_lines = ["Environment=PYTHONUTF8=1"]
    if tz_name:
        env_lines.append(f"Environment=TZ={tz_name}")
    env_block = "\n".join(env_lines)
    service = (
        "[Unit]\n"
        "Description=Vault Yandex Music daily monitor and restorer\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={project_root}\n"
        f"{env_block}\n"
        f"ExecStart={py_exe} -u -m ymexport.scheduler\n"
        "Nice=10\n"
        "IOSchedulingClass=idle\n"
    )
    timer = (
        "[Unit]\n"
        "Description=Run Vault Yandex Music check daily with hourly catch-up\n\n"
        "[Timer]\n"
        f"OnCalendar=*-*-* {local_h:02d}:{local_m:02d}:00\n"
        "OnCalendar=hourly\n"
        "Persistent=true\n"
        f"Unit={LINUX_MONITOR_UNIT}.service\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return {
        f"{LINUX_MONITOR_UNIT}.service": service,
        f"{LINUX_MONITOR_UNIT}.timer": timer,
    }


def render_systemd_bot_unit(project_root: Path) -> str:
    """Generate a systemd --user unit for the persistent Telegram bot."""
    py_exe = _preferred_python(project_root)
    return (
        "[Unit]\n"
        "Description=Vault Telegram bot\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={project_root}\n"
        "Environment=PYTHONUTF8=1\n"
        f"ExecStart={py_exe} -u -m ymexport.telegram_notify --bot --quiet\n"
        "Restart=on-failure\n"
        "RestartSec=30\n"
        "Nice=10\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def install_scheduler(project_root: Path = PROJECT_ROOT) -> tuple[bool, str]:
    cfg = load_restore_config(project_root / "data" / "monitoring" / "restore-config.json")
    hour = max(0, min(23, int(cfg.get("schedule_hour", 18))))
    minute = max(0, min(59, int(cfg.get("schedule_minute", 0))))
    tz_name = str(cfg.get("timezone") or "").strip()
    local_h, local_m = convert_schedule_to_local_time(hour, minute, tz_name)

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
        # launchd evaluates StartCalendarInterval in system local time, so pass converted local_h/local_m.
        payload = {
            "Label": MACOS_LABEL,
            "ProgramArguments": [py_exe, "-u", "-m", "ymexport.scheduler"],
            "WorkingDirectory": str(project_root),
            "EnvironmentVariables": env_vars,
            "RunAtLoad": True,
            "StartCalendarInterval": {"Hour": local_h, "Minute": local_m},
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
            tz_note = f" (локально {local_h:02d}:{local_m:02d})" if (local_h, local_m) != (hour, minute) else ""
            return True, f"Фоновое расписание macOS установлено ({MACOS_LABEL}, ежедневно в {hour:02d}:{minute:02d}{tz_note} + почасовой подхват)."
        return False, f"Не удалось загрузить LaunchAgent: {(res.stderr or res.stdout).strip()}"

    if IS_WINDOWS:
        ps1 = project_root / "scripts" / "windows" / "install-scheduler.ps1"
        res = subprocess.run(
            [
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(ps1),
                "-LocalHour", str(local_h),
                "-LocalMinute", str(local_m),
            ],
            check=False,
            **hidden_subprocess_kwargs(),
        )
        if res.returncode == 0:
            tz_note = f" (локально {local_h:02d}:{local_m:02d})" if (local_h, local_m) != (hour, minute) else ""
            return True, f"Задача YandexMusicVault установлена в Планировщике заданий Windows ({hour:02d}:{minute:02d}{tz_note})."
        return False, "Не удалось установить задачу в Планировщике заданий Windows."

    units = render_systemd_monitor_units(project_root, hour, minute, tz_name)
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    try:
        unit_dir.mkdir(parents=True, exist_ok=True)
        for fname, content in units.items():
            (unit_dir / fname).write_text(content, encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, capture_output=True)
        res = subprocess.run(
            ["systemctl", "--user", "enable", "--now", f"{LINUX_MONITOR_UNIT}.timer"],
            check=False,
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return True, f"Юниты systemd --user установлены и включены ({unit_dir / (LINUX_MONITOR_UNIT + '.timer')})."
        return True, (
            f"Юниты systemd --user записаны в {unit_dir}.\n"
            f"Для активации выполни:\n"
            f"  systemctl --user daemon-reload && systemctl --user enable --now {LINUX_MONITOR_UNIT}.timer"
        )
    except OSError as exc:
        logger.warning("Не удалось записать systemd unit-файлы: %s", exc)
        rendered = "\n\n".join(f"# ~/.config/systemd/user/{k}\n{v}" for k, v in units.items())
        return True, (
            "Сохрани эти юниты в ~/.config/systemd/user/ и выполни "
            f"`systemctl --user daemon-reload && systemctl --user enable --now {LINUX_MONITOR_UNIT}.timer`:\n\n{rendered}"
        )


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
            **hidden_subprocess_kwargs(),
        )
        return res.returncode == 0, "Задача Windows удалена." if res.returncode == 0 else "Ошибка удаления задачи Windows."

    unit_dir = Path.home() / ".config" / "systemd" / "user"
    subprocess.run(["systemctl", "--user", "disable", "--now", f"{LINUX_MONITOR_UNIT}.timer"], check=False, capture_output=True)
    for suffix in (".timer", ".service"):
        (unit_dir / f"{LINUX_MONITOR_UNIT}{suffix}").unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, capture_output=True)
    return True, f"Юниты systemd --user ({LINUX_MONITOR_UNIT}) отключены и удалены."


def is_scheduler_installed() -> bool:
    if sys.platform == "darwin":
        return (Path.home() / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist").is_file()
    if IS_WINDOWS:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "if (Get-ScheduledTask -TaskName 'YandexMusicVault' -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"],
            capture_output=True, check=False,
            **hidden_subprocess_kwargs(),
        )
        return res.returncode == 0
    return (Path.home() / ".config" / "systemd" / "user" / f"{LINUX_MONITOR_UNIT}.timer").is_file()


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
        # KeepAlive only on crash (non-zero exit), so clean exit (no config / lock held / 401) won't spin forever.
        payload = {
            "Label": MACOS_BOT_LABEL,
            "ProgramArguments": [py_exe, "-u", "-m", "ymexport.telegram_notify", "--bot", "--quiet"],
            "WorkingDirectory": str(project_root),
            "EnvironmentVariables": {
                "PYTHONUTF8": "1",
                "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            },
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 30,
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
            **hidden_subprocess_kwargs(),
        )
        return (
            res.returncode == 0,
            "Фоновый Telegram-бот запущен и добавлен в автозапуск Windows (YandexMusicVaultBot)."
            if res.returncode == 0 else "Не удалось установить фоновый сервис Telegram-бота на Windows.",
        )

    unit_content = render_systemd_bot_unit(project_root)
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    try:
        unit_dir.mkdir(parents=True, exist_ok=True)
        unit_path = unit_dir / f"{LINUX_BOT_UNIT}.service"
        unit_path.write_text(unit_content, encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, capture_output=True)
        res = subprocess.run(
            ["systemctl", "--user", "enable", "--now", f"{LINUX_BOT_UNIT}.service"],
            check=False,
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return True, f"Фоновый Telegram-бот запущен в systemd --user ({unit_path})."
        return True, (
            f"Юнит бота записан в {unit_path}.\n"
            f"Запусти командой:\n  systemctl --user daemon-reload && systemctl --user enable --now {LINUX_BOT_UNIT}.service"
        )
    except OSError as exc:
        logger.warning("Не удалось записать systemd unit бота: %s", exc)
        return True, f"Сохрани в ~/.config/systemd/user/{LINUX_BOT_UNIT}.service:\n\n{unit_content}"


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
            **hidden_subprocess_kwargs(),
        )
        return res.returncode == 0, "Фоновый Telegram-бот удален из Windows." if res.returncode == 0 else "Ошибка удаления."

    unit_dir = Path.home() / ".config" / "systemd" / "user"
    subprocess.run(["systemctl", "--user", "disable", "--now", f"{LINUX_BOT_UNIT}.service"], check=False, capture_output=True)
    (unit_dir / f"{LINUX_BOT_UNIT}.service").unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, capture_output=True)
    return True, f"Юнит systemd --user ({LINUX_BOT_UNIT}.service) остановлен и удален."
