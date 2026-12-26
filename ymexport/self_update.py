"""Throttled automatic updater for yt-dlp and yt-dlp-ejs (monthly or on YouTube extractor failure)."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .archive import now
from .paths import YTDLP_UPDATE_FILE
from .platform_utils import hidden_subprocess_kwargs
from .transport import dump_json

STATE_FILE = YTDLP_UPDATE_FILE
PACKAGES = ("yt-dlp", "yt-dlp-ejs")
EXTRACTOR_BREAK_MARKERS = (
    "signature solving failed",
    "n challenge solving failed",
    "requested format is not available",
    "unable to extract",
    "failed to extract",
)


def looks_like_extractor_breakage(error_message: str) -> bool:
    low = str(error_message or "").lower()
    return any(marker in low for marker in EXTRACTOR_BREAK_MARKERS)


def _read_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _due(last_iso: str | None, interval: timedelta, current: datetime) -> bool:
    if not last_iso:
        return True
    try:
        dt = datetime.fromisoformat(last_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (current - dt) >= interval
    except ValueError:
        return True


def maybe_update_ytdlp(
    *,
    reason: str = "scheduled",
    interval_days: int = 30,
    state_path: Path = STATE_FILE,
    runner=subprocess.run,
    notify=print,
) -> dict:
    """Upgrade yt-dlp + yt-dlp-ejs via pip if interval elapsed (30d scheduled or 24h on extractor error)."""
    current = datetime.now(timezone.utc)
    state = _read_state(state_path)
    interval = timedelta(hours=24) if reason == "extractor_error" else timedelta(days=max(1, int(interval_days)))
    if not _due(state.get("last_attempt_at"), interval, current):
        return {"updated": False, "skipped": True, "reason": "cooldown"}

    state["last_attempt_at"] = current.isoformat()
    state["last_reason"] = reason
    try:
        proc = runner(
            [sys.executable, "-m", "pip", "install", "-U", "--quiet", *PACKAGES],
            capture_output=True,
            text=True,
            timeout=150,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        ok = proc.returncode == 0
        state["last_exit_code"] = proc.returncode
        if ok:
            state["last_updated_at"] = now()
            state.pop("last_error", None)
            notify(f"Обновлены пакеты {', '.join(PACKAGES)} ({reason}).")
        else:
            state["last_error"] = (proc.stderr or proc.stdout or "")[:300].strip()
    except (OSError, subprocess.SubprocessError) as exc:
        ok = False
        state["last_exit_code"] = 1
        state["last_error"] = str(exc)[:300]

    dump_json(state_path, state)
    return {"updated": ok, "skipped": False, "reason": reason, "error": state.get("last_error", "")}
