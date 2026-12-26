"""Canonical filesystem paths and timezone helpers for Vault."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCAL_DIR = PROJECT_ROOT / ".local"
DATA_DIR = PROJECT_ROOT / "data"
MONITORING_DIR = DATA_DIR / "monitoring"
RESTORE_QUEUE_DIR = DATA_DIR / "restore-queue"
MANUAL_FILES_DIR = DATA_DIR / "manual-files"
REPORTS_DIR = PROJECT_ROOT / "reports"

TOKEN_FILE = LOCAL_DIR / "yandex-token.json"
TELEGRAM_CREDS_FILE = LOCAL_DIR / "telegram-bot.json"
YOUTUBE_COOKIES_FILE = LOCAL_DIR / "youtube-cookies.txt"

CONFIG_FILE = MONITORING_DIR / "restore-config.json"
STATE_FILE = MONITORING_DIR / "state.json"
SCHEDULER_STATUS_FILE = MONITORING_DIR / "scheduler-status.json"
TELEGRAM_STATE_FILE = MONITORING_DIR / "telegram-state.json"
YTDLP_UPDATE_FILE = MONITORING_DIR / "ytdlp-update.json"

CATALOG_REPORT_NAME = "catalog.html"
MISSING_REPORT_NAME = "missing-tracks.html"
CATALOG_REPORT = REPORTS_DIR / CATALOG_REPORT_NAME
MISSING_REPORT = REPORTS_DIR / MISSING_REPORT_NAME


def local_timezone():
    """Return the system's current local timezone."""
    return datetime.now().astimezone().tzinfo


def configured_timezone(config_path: Path = CONFIG_FILE):
    """Return (tzinfo, display_label) from restore-config.json or system local timezone."""
    tz_name = ""
    try:
        data = json.loads(Path(config_path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            tz_name = str(data.get("timezone") or "").strip()
    except (FileNotFoundError, ValueError, OSError):
        pass
    if tz_name:
        try:
            tz = ZoneInfo(tz_name)
            return tz, tz_name
        except ZoneInfoNotFoundError:
            pass
    tz = local_timezone()
    label = datetime.now(tz).tzname() or "местное время"
    return tz, label
