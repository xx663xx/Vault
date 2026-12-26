#!/bin/zsh
ROOT="${0:A:h:h:h}"
cd "$ROOT" || exit 1
export PYTHONUTF8=1

PY="$ROOT/.venv/bin/python"
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3)"
fi
if [[ -z "$PY" || ! -x "$PY" ]]; then
  echo "Ошибка: не найден python3. Установи Python 3.11+ и повтори."
  printf '\nДля закрытия окна нажми Enter.\n'
  read -r
  exit 1
fi

LABEL="com.ymvault.monitor"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_DIR="$HOME/Library/Logs/YandexMusicVault"
mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR"

"$PY" - "$ROOT" "$PY" "$PLIST" "$LOG_DIR" "$LABEL" <<'PYEOF'
import json
import os
import plistlib
import sys
from pathlib import Path

root, py_exe, plist_path, log_dir, label = sys.argv[1:6]
hour, minute = 18, 0
tz_name = ""
cfg_path = Path(root) / "data" / "monitoring" / "restore-config.json"
if cfg_path.is_file():
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        hour = max(0, min(23, int(cfg.get("schedule_hour", 18))))
        minute = max(0, min(59, int(cfg.get("schedule_minute", 0))))
        tz_name = str(cfg.get("timezone") or "").strip()
    except (OSError, ValueError, TypeError):
        pass

env_vars = {
    "PYTHONUTF8": "1",
    "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
}
if tz_name:
    env_vars["TZ"] = tz_name

payload = {
    "Label": label,
    "ProgramArguments": [py_exe, "-u", "-m", "ymexport.scheduler"],
    "WorkingDirectory": root,
    "EnvironmentVariables": env_vars,
    "RunAtLoad": True,
    "StartCalendarInterval": {"Hour": hour, "Minute": minute},
    "StartInterval": 3600,
    "LowPriorityIO": True,
    "Nice": 10,
    "ProcessType": "Background",
    "StandardOutPath": str(Path(log_dir) / "launchd.log"),
    "StandardErrorPath": str(Path(log_dir) / "launchd-error.log"),
}
target = Path(plist_path)
target.write_bytes(plistlib.dumps(payload))
os.chmod(target, 0o600)
print(f"Сохранен LaunchAgent: {target} (ежедневно в {hour:02d}:{minute:02d} + почасовой подхват)")
PYEOF

UID_NUM="$(id -u)"
launchctl bootout "gui/$UID_NUM" "$PLIST" 2>/dev/null || true
LEGACY_PLIST="$HOME/Library/LaunchAgents/ru.local.yandex-music-monitor.plist"
if [[ -f "$LEGACY_PLIST" ]]; then
  launchctl bootout "gui/$UID_NUM" "$LEGACY_PLIST" 2>/dev/null || true
  rm -f "$LEGACY_PLIST"
  echo "Удален старый LaunchAgent (ru.local.yandex-music-monitor)."
fi

launchctl bootstrap "gui/$UID_NUM" "$PLIST"
result=$?
if [[ "$result" == 0 ]]; then
  echo ""
  echo "Готово! Фоновое расписание macOS установлено."
  echo "Проверить статус: launchctl print gui/$UID_NUM/$LABEL"
  echo "Включить запись в реальные плейлисты: scripts/macos/enable-auto-restore.command"
fi
printf '\nДля закрытия окна нажми Enter.\n'
read -r
exit "$result"
