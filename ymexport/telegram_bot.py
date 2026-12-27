"""Interactive inline-keyboard Telegram bot for Vault."""
from __future__ import annotations

import html
import importlib.metadata
import inspect
import json
import logging
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from .archive import now
from .exporter import base_id
from .logging_utils import configure_logging
from .paths import (
    CATALOG_REPORT_NAME,
    CONFIG_FILE,
    MANUAL_FILES_DIR,
    MISSING_REPORT_NAME,
    REPORTS_DIR,
    RESTORE_QUEUE_DIR,
    SCHEDULER_STATUS_FILE,
    STATE_FILE,
    TELEGRAM_CREDS_FILE,
    TELEGRAM_STATE_FILE,
    TOKEN_FILE,
    YOUTUBE_COOKIES_FILE,
    configured_timezone,
)
from .storage import LockBusyError, read_json, read_json_cached, update_json_locked
from .transport import ApiError, Http, Yandex, dump_json, poll_device_login, start_device_login

logger = logging.getLogger("ymexport.telegram_bot")

URL_RE = re.compile(r"https?://\S+", re.I)
EXPLICIT_TRACK_ID_RE = re.compile(r"\bID\s*[:#]?\s*(\d{3,})\b", re.I)
TRACK_ID_MSG_RE = re.compile(r"(?:^|\bID\s*[:#]?\s*)(\d{3,})", re.I)
AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus", ".aac", ".aiff"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_TG_FILE_BYTES = 20 * 1024 * 1024

TIMEZONE_CHOICES = (
    ("", "Системный"),
    ("Europe/Kaliningrad", "Калининград (+2)"),
    ("Europe/Moscow", "Москва (+3)"),
    ("Europe/Samara", "Самара (+4)"),
    ("Asia/Yekaterinburg", "Екатеринбург (+5)"),
    ("Asia/Omsk", "Омск (+6)"),
    ("Asia/Krasnoyarsk", "Красноярск (+7)"),
    ("Asia/Irkutsk", "Иркутск (+8)"),
    ("Asia/Yakutsk", "Якутск (+9)"),
    ("Asia/Vladivostok", "Владивосток (+10)"),
)
TIME_HOURS = (9, 12, 15, 18, 20, 22, 0)
RETRY_CYCLE = (1, 3, 7, 14)
COOKIES_CYCLE = ("", "chrome", "safari", "firefox", "edge")

ORIGIN_NAMES = {
    "yandex_catalog": "каталог Яндекса",
    "soundcloud": "SoundCloud",
    "youtube": "YouTube",
    "bandcamp": "Bandcamp",
    "manual_url": "по ссылке",
    "manual_file": "из файла",
    "local_library": "локальный файл",
}


class TelegramApiError(Exception):
    """Structured Telegram Bot API error preserving HTTP status and Telegram description."""

    def __init__(self, description: str, status: int | None = None, retry_after: int | None = None):
        super().__init__(description)
        self.status = status
        self.description = description
        self.retry_after = retry_after


def _encode_multipart_fields(fields: dict[str, str], file_field: str, filename: str, payload: bytes, content_type: str):
    boundary = "----VaultTg" + uuid.uuid4().hex
    parts: list[bytes] = []
    for key, value in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    safe_name = filename.replace('"', "").replace("\r", "").replace("\n", "")
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
        + payload
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class TelegramApi:
    """Stdlib Telegram Bot API client supporting inline keyboards, audio previews, and file downloads."""

    def __init__(self, bot_token: str):
        self.bot_token = bot_token.strip()
        self.last_error: tuple[int | None, str] | None = None

    def call(
        self,
        method: str,
        payload: dict | None = None,
        *,
        timeout: int = 20,
        raise_on_error: bool = False,
    ) -> dict | None:
        self.last_error = None
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read(1024 * 1024))
                if isinstance(data, dict):
                    if not data.get("ok"):
                        code = data.get("error_code")
                        desc = str(data.get("description") or "Telegram API error")
                        retry_after = (data.get("parameters") or {}).get("retry_after")
                        self.last_error = (code, desc)
                        if raise_on_error:
                            raise TelegramApiError(desc, status=code, retry_after=retry_after)
                    return data
                return None
        except urllib.error.HTTPError as exc:
            desc = f"HTTP {exc.code}"
            retry_after = None
            try:
                err_data = json.loads(exc.read(65536))
                if isinstance(err_data, dict):
                    desc = str(err_data.get("description") or desc)
                    retry_after = (err_data.get("parameters") or {}).get("retry_after")
            except (OSError, ValueError):
                pass
            self.last_error = (exc.code, desc)
            if "message is not modified" not in desc.lower():
                logger.warning("Telegram API %s HTTP %s: %s", method, exc.code, desc)
            if raise_on_error:
                raise TelegramApiError(desc, status=exc.code, retry_after=retry_after) from None
            return None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            self.last_error = (None, str(exc))
            logger.warning("Telegram API %s error: %s", method, exc)
            if raise_on_error:
                raise TelegramApiError(str(exc), status=None) from None
            return None

    def send_message_returning_id(self, chat_id: str, text: str, reply_markup: dict | None = None) -> int | None:
        payload: dict = {
            "chat_id": str(chat_id),
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        res = self.call("sendMessage", payload)
        if res and res.get("ok") and isinstance(res.get("result"), dict):
            mid = res["result"].get("message_id")
            return int(mid) if mid is not None else None
        return None

    def send_message(self, chat_id: str, text: str, reply_markup: dict | None = None) -> bool:
        return self.send_message_returning_id(chat_id, text, reply_markup) is not None

    def edit_message(self, chat_id: str, message_id: int, text: str, reply_markup: dict | None = None) -> bool:
        payload: dict = {
            "chat_id": str(chat_id),
            "message_id": int(message_id),
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        res = self.call("editMessageText", payload)
        if res and res.get("ok"):
            return True
        if self.last_error and self.last_error[0] == 400 and "message is not modified" in self.last_error[1].lower():
            return True
        return False

    def answer_callback(self, callback_id: str, text: str = "") -> bool:
        payload: dict = {"callback_query_id": str(callback_id)}
        if text:
            payload["text"] = text[:180]
        res = self.call("answerCallbackQuery", payload)
        return bool(res and res.get("ok"))

    def send_audio(
        self,
        chat_id: str,
        audio_path: Path,
        *,
        caption: str = "",
        title: str = "",
        performer: str = "",
        reply_markup: dict | None = None,
    ) -> bool:
        path = Path(audio_path)
        if not path.is_file() or path.stat().st_size > MAX_TG_FILE_BYTES:
            return False
        fields: dict[str, str] = {"chat_id": str(chat_id), "parse_mode": "HTML"}
        if caption:
            fields["caption"] = caption[:1000]
        if title:
            fields["title"] = title[:120]
        if performer:
            fields["performer"] = performer[:120]
        if reply_markup is not None:
            fields["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        body, content_type = _encode_multipart_fields(fields, "audio", path.name, path.read_bytes(), "audio/mpeg")
        url = f"https://api.telegram.org/bot{self.bot_token}/sendAudio"
        req = urllib.request.Request(url, data=body, headers={"Content-Type": content_type}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read(262144))
                return bool(isinstance(data, dict) and data.get("ok"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return False

    def send_document(
        self,
        chat_id: str,
        file_path: Path,
        *,
        caption: str = "",
        reply_markup: dict | None = None,
    ) -> bool:
        path = Path(file_path)
        if not path.is_file() or path.stat().st_size > MAX_TG_FILE_BYTES:
            return False
        fields: dict[str, str] = {"chat_id": str(chat_id), "parse_mode": "HTML"}
        if caption:
            fields["caption"] = caption[:1000]
        if reply_markup is not None:
            fields["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        ctype = "text/html; charset=utf-8" if path.suffix.lower() == ".html" else "application/octet-stream"
        body, content_type = _encode_multipart_fields(fields, "document", path.name, path.read_bytes(), ctype)
        url = f"https://api.telegram.org/bot{self.bot_token}/sendDocument"
        req = urllib.request.Request(url, data=body, headers={"Content-Type": content_type}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read(262144))
                return bool(isinstance(data, dict) and data.get("ok"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return False

    def download_file(
        self,
        file_id: str,
        dest_dir: Path,
        filename_stem: str,
        default_ext: str = ".mp3",
        *,
        allowed_exts: set[str] | None = None,
    ) -> Path | None:
        info = self.call("getFile", {"file_id": str(file_id)}, timeout=20)
        result = info.get("result") if isinstance(info, dict) and info.get("ok") else None
        if not isinstance(result, dict) or not result.get("file_path"):
            return None
        file_size = result.get("file_size") or 0
        if file_size and int(file_size) > MAX_TG_FILE_BYTES:
            return None
        file_path = str(result["file_path"]).lstrip("/")
        if ".." in file_path:
            return None
        valid_exts = allowed_exts if allowed_exts is not None else AUDIO_EXTS
        ext = Path(file_path).suffix.lower()
        if ext not in valid_exts:
            ext = default_ext if default_ext in valid_exts else next(iter(valid_exts), ".bin")
        dl_url = f"https://api.telegram.org/file/bot{self.bot_token}/{file_path}"
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = dest_dir / f"{filename_stem}{ext}"
        try:
            with urllib.request.urlopen(dl_url, timeout=90) as resp:
                data = resp.read(MAX_TG_FILE_BYTES + 1)
            if not data or len(data) > MAX_TG_FILE_BYTES:
                return None
            from .transport import private_write
            private_write(target, data)
            return target
        except (urllib.error.URLError, TimeoutError, OSError):
            return None

    def get_updates(
        self,
        *,
        offset: int | None = None,
        timeout: int = 0,
        raise_on_error: bool = False,
    ) -> list[dict]:
        payload: dict = {"limit": 50, "timeout": int(timeout), "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = int(offset)
        res = self.call("getUpdates", payload, timeout=max(20, int(timeout) + 15), raise_on_error=raise_on_error)
        if not res or not res.get("ok"):
            return []
        items = res.get("result")
        return items if isinstance(items, list) else []

    def set_commands(self) -> bool:
        return bool(self.call("setMyCommands", {
            "commands": [
                {"command": "menu", "description": "Главное меню"},
                {"command": "update", "description": "Проверить медиатеку сейчас"},
                {"command": "help", "description": "Справка"},
            ]
        }))


def save_manual_source(
    track_id: str,
    url: str,
    *,
    skip_quality_check: bool = False,
    library_dir: Path = MANUAL_FILES_DIR,
) -> Path:
    """Persist a manual track URL into data/manual-files/manual-sources.json under a file lock."""
    library_dir = Path(library_dir)
    library_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = library_dir / "manual-sources.json"
    tid = base_id(track_id.strip())

    def _mutate(data: dict) -> dict:
        existing = data.get(tid)
        cover_file = existing.get("cover_file", "") if isinstance(existing, dict) else ""
        cover_url = existing.get("cover_url", "") if isinstance(existing, dict) else ""
        if skip_quality_check or cover_file or cover_url:
            entry = {"url": url.strip(), "cover_url": cover_url, "skip_quality_check": bool(skip_quality_check)}
            if cover_file:
                entry["cover_file"] = cover_file
            data[tid] = entry
        else:
            data[tid] = url.strip()
        return data

    update_json_locked(path, _mutate)
    return path


def save_manual_file(
    track_id: str,
    file_path: Path,
    *,
    skip_quality_check: bool = True,
    library_dir: Path = MANUAL_FILES_DIR,
) -> Path:
    """Bind a local audio file (forwarded via Telegram or approved preview) to a track ID under a file lock."""
    library_dir = Path(library_dir)
    library_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = library_dir / "manual-sources.json"
    tid = base_id(track_id.strip())

    def _mutate(data: dict) -> dict:
        existing = data.get(tid)
        cover_file = existing.get("cover_file", "") if isinstance(existing, dict) else ""
        cover_url = existing.get("cover_url", "") if isinstance(existing, dict) else ""
        entry = {"file": str(Path(file_path).resolve()), "cover_url": cover_url, "skip_quality_check": bool(skip_quality_check)}
        if cover_file:
            entry["cover_file"] = cover_file
        data[tid] = entry
        return data

    update_json_locked(path, _mutate)
    return path


def save_manual_cover(
    track_id: str,
    cover_path: Path,
    *,
    library_dir: Path = MANUAL_FILES_DIR,
) -> Path:
    """Bind a local cover image (sent via Telegram) to a track ID without overwriting its audio source."""
    library_dir = Path(library_dir)
    library_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = library_dir / "manual-sources.json"
    tid = base_id(track_id.strip())
    resolved = str(Path(cover_path).resolve())

    def _mutate(data: dict) -> dict:
        existing = data.get(tid)
        if isinstance(existing, str):
            data[tid] = {"url": existing, "cover_file": resolved, "cover_url": "", "skip_quality_check": False}
        elif isinstance(existing, dict):
            data[tid] = {**existing, "cover_file": resolved}
        else:
            data[tid] = {"cover_file": resolved}
        return data

    update_json_locked(path, _mutate)
    return path


def save_manual_cover_url(
    track_id: str,
    cover_url: str,
    *,
    library_dir: Path = MANUAL_FILES_DIR,
) -> Path:
    """Bind a direct HTTPS cover image URL to a track ID without overwriting its audio source."""
    library_dir = Path(library_dir)
    library_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = library_dir / "manual-sources.json"
    tid = base_id(track_id.strip())
    clean_url = cover_url.strip()

    def _mutate(data: dict) -> dict:
        existing = data.get(tid)
        if isinstance(existing, str):
            data[tid] = {"url": existing, "cover_url": clean_url, "cover_file": "", "skip_quality_check": False}
        elif isinstance(existing, dict):
            data[tid] = {**existing, "cover_url": clean_url, "cover_file": ""}
        else:
            data[tid] = {"cover_url": clean_url}
        return data

    update_json_locked(path, _mutate)
    return path


def _parse_manual_link_text(
    text: str,
    *,
    default_track_id: str = "",
    reply_text: str = "",
    known_ids: set[str] | None = None,
) -> tuple[str, str, bool] | None:
    """Extract (track_id, url, skip_quality_check). Selected track takes priority over caption numbers."""
    url_match = URL_RE.search(text or "")
    if not url_match:
        return None
    url = url_match.group(0).rstrip(".,);]")
    skip_q = bool(re.search(r"\b(force|skip)\b", text or "", re.I))
    before = (text or "")[:url_match.start()].strip()

    # 1. Explicit track selected by button takes top priority unless user explicitly wrote "ID <num>".
    explicit_m = EXPLICIT_TRACK_ID_RE.search(before)
    tid = base_id(explicit_m.group(1)) if explicit_m else ""
    if not tid and default_track_id:
        tid = base_id(default_track_id)
    if not tid and before:
        # Accept bare number before URL only if it matches known_ids (or no catalog filter provided).
        for m in re.finditer(r"\b(\d{3,})\b", before):
            cand = base_id(m.group(1))
            if known_ids is None or cand in known_ids:
                tid = cand
                break
        if not tid and known_ids is None:
            m = re.search(r"\b(\d{3,})\b", before)
            if m:
                tid = base_id(m.group(1))
    if not tid and reply_text:
        m = TRACK_ID_MSG_RE.search(reply_text)
        if m:
            tid = base_id(m.group(1))
    if not tid:
        return None
    return tid, url, skip_q


def _extract_track_id_from_text(
    text: str,
    *,
    default_track_id: str = "",
    reply_text: str = "",
    known_ids: set[str] | None = None,
) -> str:
    """Resolve track ID for forwarded audio. Selected track ALWAYS beats caption numbers like '2024' or '320 kbps'."""
    if default_track_id:
        return base_id(default_track_id)
    explicit_m = EXPLICIT_TRACK_ID_RE.search(text or "")
    if explicit_m:
        cand = base_id(explicit_m.group(1))
        if known_ids is None or cand in known_ids:
            return cand
    if reply_text:
        rm = TRACK_ID_MSG_RE.search(reply_text)
        if rm:
            cand = base_id(rm.group(1))
            if known_ids is None or cand in known_ids:
                return cand
    # Bare number in caption: only accept if validated against known track IDs (never '2024' or '320').
    stripped = (text or "").strip()
    if known_ids is not None:
        for m in re.finditer(r"\b(\d{3,})\b", stripped):
            cand = base_id(m.group(1))
            if cand in known_ids:
                return cand
    elif re.fullmatch(r"\d{3,}", stripped):
        return base_id(stripped)
    return ""


def _kb(rows: list[list[dict | tuple[str, str]]]) -> dict:
    keyboard = []
    for row in rows:
        if not row:
            continue
        rendered = []
        for btn in row:
            if isinstance(btn, dict):
                rendered.append(btn)
            else:
                label, data = btn
                rendered.append({"text": label, "callback_data": data})
        keyboard.append(rendered)
    return {"inline_keyboard": keyboard}


def _on_off(flag: bool) -> str:
    return "ВКЛ" if flag else "ВЫКЛ"


def _shorten(text: str, limit: int = 38) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _short_problem_tag(item: dict) -> str:
    status = str(item.get("status") or "")
    err = str(item.get("last_error") or "").lower()
    if "cookies" in err or "авторизацию" in err:
        return "нужны cookies YouTube"
    mapping = {
        "source_not_found": "не найден",
        "low_audio_quality": "низкое качество",
        "missing_cover": "нет обложки",
        "network_error": "временный сбой сети",
        "failed": "ошибка загрузки",
        "preparation_failed": "ошибка сборки",
        "no_writable_destinations": "нет доступных плейлистов",
    }
    return mapping.get(status, status or "в очереди")


class TelegramBotController:
    """Handler for inline buttons, settings, audio previews, file forwarding, and Yandex login."""

    def __init__(
        self,
        api: TelegramApi,
        chat_id: str,
        *,
        config_path: Path = CONFIG_FILE,
        state_path: Path = STATE_FILE,
        queue_dir: Path = RESTORE_QUEUE_DIR,
        library_dir: Path = MANUAL_FILES_DIR,
        tg_state_path: Path = TELEGRAM_STATE_FILE,
        token_path: Path = TOKEN_FILE,
        sched_status_path: Path = SCHEDULER_STATUS_FILE,
        reports_dir: Path = REPORTS_DIR,
        update_runner=None,
        restore_runner=None,
        playlist_restorer=None,
        candidate_finder=None,
        scheduler_sync_fn=None,
        login_starter=None,
        login_poller=None,
        inside_monitor: bool = False,
        wait_background: bool = False,
        clock=None,
    ):
        self.api = api
        self.chat_id = str(chat_id)
        self.config_path = Path(config_path)
        self.state_path = Path(state_path)
        self.queue_dir = Path(queue_dir)
        self.library_dir = Path(library_dir)
        self.tg_state_path = Path(tg_state_path)
        self.token_path = Path(token_path)
        self.sched_status_path = Path(sched_status_path)
        self.reports_dir = Path(reports_dir)
        self.update_runner = update_runner or self._default_update_runner
        self.restore_runner = restore_runner or self._default_restore_runner
        self.playlist_restorer = playlist_restorer or self._default_playlist_restorer
        self.candidate_finder = candidate_finder or self._default_candidate_finder
        self.scheduler_sync_fn = scheduler_sync_fn or self._default_scheduler_sync
        self.login_starter = login_starter or (lambda: start_device_login(Http()))
        self.login_poller = login_poller or (lambda code: poll_device_login(Http(), code, max_wait=300.0))
        self.inside_monitor = bool(inside_monitor)
        self.wait_background = bool(wait_background)
        self.clock = clock
        self._login_lock = threading.Lock()
        self._login_active = False
        self._op_lock = threading.Lock()
        self._active_op: str | None = None
        self._exact_handlers = {
            "noop": self._cb_noop,
            "menu:home": self._cb_menu_home,
            "menu:queue": self._cb_menu_queue,
            "menu:status": self._cb_menu_queue,
            "menu:links": self._cb_menu_queue,
            "menu:history": self._cb_menu_history,
            "menu:settings": self._cb_menu_settings,
            "menu:auto_preview": self._cb_menu_auto_preview,
            "menu:time": self._cb_menu_time,
            "menu:tz": self._cb_menu_tz,
            "menu:help": self._cb_menu_help,
            "menu:diag": self._cb_menu_diag,
            "menu:deleted_playlists": self._cb_menu_deleted_playlists,
            "gray_all_confirm": self._cb_gray_all_confirm,
            "act:restore_gray_all": self._cb_restore_gray_all,
            "act:yandex_login": self._cb_yandex_login,
            "act:update": self._cb_update,
            "act:restore": self._cb_restore_queue,
            "act:send_report": self._cb_send_report,
            "set:cycle:retry": self._cb_cycle_retry,
            "set:cycle:cookies": self._cb_cycle_cookies,
            "set:cycle:notify_level": self._cb_cycle_notify_level,
        }
        self._prefix_handlers = (
            ("track:", self._cb_track),
            ("queue:", self._cb_queue_page),
            ("history:", self._cb_history_page),
            ("ignored:", self._cb_ignored_page),
            ("cands:", self._cb_find_candidates),
            ("pickcand:", self._cb_pick_candidate),
            ("gray:", self._cb_gray_page),
            ("graypick:", self._cb_gray_pick),
            ("linkpick:", self._cb_link_pick),
            ("coverpick:", self._cb_cover_pick),
            ("ignore:", self._cb_ignore),
            ("unignore:", self._cb_unignore),
            ("send_preview:", self._cb_send_preview),
            ("approve_preview:", self._cb_approve_preview),
            ("set:toggle:", self._cb_set_toggle),
            ("set:hour_delta:", self._cb_set_hour_delta),
            ("set:hour:", self._cb_set_hour),
            ("set:tz:", self._cb_set_tz),
            ("act:restore_one:", self._cb_restore_one),
            ("act:apply_one:", self._cb_apply_one),
            ("delpl_confirm:", self._cb_deleted_playlist_confirm),
            ("act:restore_playlist:", self._cb_restore_playlist),
        )

    def _cfg(self) -> dict:
        from .pipeline import load_restore_config
        return load_restore_config(self.config_path)

    def _save_cfg(self, patch: dict) -> dict:
        from .pipeline import save_restore_config
        return save_restore_config({**self._cfg(), **patch}, self.config_path)

    def _tg_state(self) -> dict:
        data = read_json(self.tg_state_path)
        data.setdefault("schema", 1)
        data.setdefault("tracks", {})
        return data

    def _update_tg_state(self, mutator) -> dict:
        def _wrapped(cur: dict) -> dict:
            cur.setdefault("schema", 1)
            cur.setdefault("tracks", {})
            updated = mutator(cur)
            result = cur if updated is None else updated
            result["updated_at"] = now()
            return result
        return update_json_locked(self.tg_state_path, _wrapped, default={"schema": 1, "tracks": {}})

    def _ledger(self) -> dict:
        return read_json(self.queue_dir / "restore-state.json")

    def _catalog_state(self) -> dict:
        return read_json_cached(self.state_path)

    def _known_track_ids(self) -> set[str]:
        ids: set[str] = set()
        for tid in (self._ledger().get("tracks") or {}):
            ids.add(base_id(tid))
        for tid in (self._catalog_state().get("tracks") or {}):
            ids.add(base_id(tid))
        return ids

    def _last_run(self) -> dict:
        return read_json(self.state_path.parent / "last-run.json")

    def _sched_status(self) -> dict:
        return read_json(self.sched_status_path)

    def _default_scheduler_sync(self) -> bool:
        from .os_scheduler import sync_scheduler_if_installed
        return sync_scheduler_if_installed()

    def _default_candidate_finder(self, source: dict) -> list[dict]:
        from .sources import find_relaxed_external_candidates
        return find_relaxed_external_candidates(source, max_results=3)

    def _call_update_runner(self, *, progress_cb=None) -> tuple[bool, str]:
        kwargs: dict = {}
        if progress_cb is not None:
            try:
                params = inspect.signature(self.update_runner).parameters
                if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()) or "progress_cb" in params:
                    kwargs["progress_cb"] = progress_cb
            except (TypeError, ValueError):
                pass
        return self.update_runner(**kwargs)

    def _default_update_runner(self, *, progress_cb=None) -> tuple[bool, str]:
        from .monitor import main as monitor_main
        rc = monitor_main([], progress_cb=progress_cb)
        if rc == 0:
            lr = self._last_run()
            new_ev = int(lr.get("new_events") or 0)
            stuck = len(self._stuck_tracks())
            parts = ["✅ Проверка завершена"]
            if new_ev:
                parts.append(f"новых событий: {new_ev}")
            if stuck:
                parts.append(f"требуют внимания: {stuck}")
            return True, " · ".join(parts) + "."
        if rc == 41:
            return False, "🔑 Нужен повторный вход в Яндекс Музыку. Нажми «Войти в Яндекс» в главном меню."
        if rc == 42:
            return False, "⏳ Сейчас уже идет другая проверка или восстановление. Дождись завершения."
        if rc == 2:
            return False, "⚠️ Каталог обновлен, но конвейер восстановления завершился с ошибкой. Подробности в data/monitoring/vault.log."
        return False, f"⚠️ Проверка завершилась с кодом {rc}. Подробности в data/monitoring/vault.log."

    def _call_restore_runner(
        self,
        track_id: str | None = None,
        *,
        include_existing: bool = False,
        apply_writes: bool | None = None,
        force_retry: bool = False,
        progress_cb=None,
    ) -> tuple[bool, str]:
        """Invoke restore_runner while passing only keyword arguments it accepts (supports test stubs)."""
        kwargs: dict = {}
        try:
            params = inspect.signature(self.restore_runner).parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if has_varkw or "include_existing" in params:
                kwargs["include_existing"] = include_existing
            if has_varkw or "apply_writes" in params:
                kwargs["apply_writes"] = apply_writes
            if has_varkw or "force_retry" in params:
                kwargs["force_retry"] = force_retry
            if progress_cb is not None and (has_varkw or "progress_cb" in params):
                kwargs["progress_cb"] = progress_cb
        except (TypeError, ValueError):
            pass
        return self.restore_runner(track_id, **kwargs)

    def _default_restore_runner(
        self,
        track_id: str | None = None,
        *,
        include_existing: bool = False,
        apply_writes: bool | None = None,
        force_retry: bool = False,
        progress_cb=None,
    ) -> tuple[bool, str]:
        from .restore import main as restore_main

        should_apply = bool(self._cfg().get("auto_restore_real_playlists", False)) if apply_writes is None else bool(apply_writes)
        argv: list[str] = []
        if should_apply:
            argv.append("--apply")
        if force_retry:
            argv.append("--force-retry")
        if include_existing:
            argv.append("--include-existing-unavailable")
        if track_id:
            argv += ["--track-id", str(track_id)]
        report: dict = {}
        try:
            rc = restore_main(argv, progress_cb=progress_cb, result_out=report)
            if rc == 42:
                return False, "⏳ Сейчас уже выполняется другая операция Vault. Дождись завершения."
            if rc == 0:
                if track_id:
                    item = (self._ledger().get("tracks") or {}).get(str(track_id)) or {}
                    st = item.get("status")
                    if st == "restored":
                        return True, f"✅ Трек {item.get('artist', '')} – {item.get('title', track_id)} восстановлен."
                    if not should_apply and st in ("ready", "copy_ready"):
                        return True, (
                            f"✅ Копия для «{item.get('artist', '')} – {item.get('title', track_id)}» найдена и готова. "
                            "Автовосстановление выключено, поэтому в плейлисты трек еще не записан."
                        )
                    err = item.get("last_error") or _short_problem_tag(item)
                    return False, f"Трек {track_id}: {err}"

                restored = report.get("session_restored") or []
                ready = report.get("session_ready") or []
                failed = report.get("session_failed") or []
                skipped = int(report.get("cooldown_skipped") or 0)
                stuck = len(self._stuck_tracks())

                lines: list[str] = []
                if restored:
                    lines.append(f"✅ Восстановлено: {len(restored)}")
                    for name in restored[:8]:
                        lines.append(f"• {_shorten(name, 46)}")
                    if len(restored) > 8:
                        lines.append(f"…и еще {len(restored) - 8}")
                elif ready:
                    lines.append(f"✅ Найдено и подготовлено: {len(ready)} (режим только чтение – автовосстановление выключено)")
                    for name in ready[:6]:
                        lines.append(f"• {_shorten(name, 46)}")
                elif skipped and not failed:
                    lines.append(
                        f"ℹ️ Треки в очереди сейчас на паузе повтора ({skipped}). "
                        "Чтобы проверить конкретный трек сразу, открой его в «Требуют внимания»."
                    )
                elif failed:
                    lines.append(f"⚠️ Не удалось найти автоматически: {len(failed)}")
                else:
                    lines.append("✅ Восстановление завершено." if should_apply else "✅ Поиск завершен.")

                if failed and (restored or ready):
                    lines.append(f"\n⚠️ Остались в «Требуют внимания»: {stuck}")
                elif stuck and not failed and not skipped:
                    lines.append(f"\n📋 Требуют внимания: {stuck}")
                return True, "\n".join(lines)
            return False, f"⚠️ Восстановление завершилось с кодом {rc}."
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            if code == 42:
                return False, "⏳ Сейчас уже выполняется другая операция Vault. Дождись завершения."
            if code == 0:
                return True, "✅ Готово."
            return False, "⚠️ Не удалось выполнить восстановление. Подробности в data/monitoring/vault.log."

    def _default_playlist_restorer(self, playlist_id: str) -> tuple[bool, str]:
        from .pipeline import load_ledger, restore_deleted_playlist
        from .storage import read_yandex_token
        from .yandex_write import YandexWriteClient

        state = self._catalog_state()
        if not state:
            return False, "Каталог еще не собран."
        try:
            token = read_yandex_token(self.token_path)
            client = YandexWriteClient(token)
            ledger = load_ledger(self.queue_dir, str(state.get("account_uid") or ""))
            res = restore_deleted_playlist(client, state, ledger, self.queue_dir, playlist_id, notify=lambda *_: None)
            return True, (
                f"✅ Плейлист «{res['title']}» пересоздан ({res['new_playlist_id']}).\n"
                f"Добавлено треков: {res['tracks_added']}, пропущено недоступных: {res['skipped_unavailable']}."
            )
        except LockBusyError:
            return False, "⏳ Сейчас уже выполняется другая операция Vault. Дождись завершения."
        except Exception as exc:
            return False, f"⚠️ Не удалось пересоздать плейлист: {exc}"

    def _now_in_tz(self):
        tz, _ = configured_timezone(self.config_path)
        current = self.clock() if self.clock is not None else datetime.now(tz)
        return current.astimezone(tz), tz

    def _next_schedule_phrase(self, cfg: dict, last_run: dict) -> str:
        hour = max(0, min(23, int(cfg.get("schedule_hour", 18))))
        minute = max(0, min(59, int(cfg.get("schedule_minute", 0))))
        sched = f"{hour:02d}:{minute:02d}"
        now_local, tz = self._now_in_tz()
        today_slot = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        ran_after_today_slot = False
        if last_run.get("updated_at"):
            try:
                last_dt = datetime.fromisoformat(str(last_run["updated_at"])).astimezone(tz)
                ran_after_today_slot = last_dt >= today_slot
            except ValueError:
                ran_after_today_slot = False
        if now_local >= today_slot or ran_after_today_slot:
            return f"завтра в <b>{html.escape(sched)}</b>"
        return f"сегодня в <b>{html.escape(sched)}</b>"

    def _format_human_dt(self, iso_value: str | None) -> str:
        if not iso_value:
            return "еще не запускалась"
        try:
            now_local, tz = self._now_in_tz()
            dt = datetime.fromisoformat(iso_value).astimezone(tz)
            days_diff = (now_local.date() - dt.date()).days
            hhmm = dt.strftime("%H:%M")
            if days_diff == 0:
                return f"сегодня в {hhmm}"
            if days_diff == 1:
                return f"вчера в {hhmm}"
            return dt.strftime("%d.%m в %H:%M")
        except (ValueError, TypeError):
            return str(iso_value)[:16]

    def _stuck_tracks(self) -> list[tuple[str, dict]]:
        tracks = (self._ledger().get("tracks") or {})
        return [
            (str(tid), item)
            for tid, item in tracks.items()
            if item.get("status") not in ("restored", "available_again", "ignored")
        ]

    def _token_needs_login(self) -> bool:
        has_token = self.token_path.is_file() and bool(read_json(self.token_path).get("access_token"))
        if not has_token:
            return True
        sched = self._sched_status()
        return sched.get("exit_code") == 41

    def render_home(self) -> tuple[str, dict]:
        from .pipeline import list_deleted_playlists

        cfg = self._cfg()
        needs_login = self._token_needs_login()
        last_run = self._last_run()
        sched_status = self._sched_status()
        stuck = self._stuck_tracks()
        deleted_pls = list_deleted_playlists(self._catalog_state(), self._ledger()) if self.state_path.is_file() else []

        lines = ["<b>Vault</b>", ""]
        if needs_login:
            lines.append("🔑 <b>Нужен вход в Яндекс Музыку</b>")
            lines.append("Нажми «Войти в Яндекс» ниже, чтобы подключить аккаунт прямо с телефона.")
        elif stuck:
            lines.append(f"⚠️ <b>Требуют внимания: {len(stuck)}</b>")
            for tid, item in stuck[:4]:
                name = _shorten(f"{item.get('artist') or ''} – {item.get('title') or tid}", 42)
                lines.append(f"• {html.escape(name)} ({html.escape(_short_problem_tag(item))})")
            if len(stuck) > 4:
                lines.append(f"…и еще {len(stuck) - 4}")
        else:
            lines.append("✅ <b>Все треки на месте</b>")

        if not needs_login and int(sched_status.get("consecutive_failures") or 0) >= 2:
            lines.append(f"⚠️ Последние проверки завершились с ошибкой ({sched_status.get('consecutive_failures')} подряд)")
        elif last_run.get("pipeline_ok") is False:
            lines.append("⚠️ Последняя проверка завершилась с ошибкой восстановления")

        lines.append("")
        next_phrase = self._next_schedule_phrase(cfg, last_run)
        if last_run.get("updated_at"):
            checked = self._format_human_dt(last_run.get("updated_at"))
            lines.append(f"Проверено {html.escape(checked)} · следующая {next_phrase}")
        else:
            lines.append(f"Проверка еще не запускалась · следующая {next_phrase}")
        auto_str = "включено" if cfg.get("auto_restore_real_playlists") else "выключено"
        lines.append(f"Автовосстановление {auto_str}")

        rows: list[list[tuple[str, str]]] = []
        if needs_login:
            rows.append([("🔑 Войти в Яндекс", "act:yandex_login")])
        if stuck:
            rows.append([("🔄 Проверить сейчас", "act:update"), (f"📋 Требуют внимания ({len(stuck)})", "menu:queue")])
            rows.append([("📂 Ранее пропавшие", "gray:0"), ("📜 История", "menu:history")])
            rows.append([("⚙️ Настройки", "menu:settings")])
        else:
            rows.append([("🔄 Проверить сейчас", "act:update"), ("📂 Ранее пропавшие", "gray:0")])
            rows.append([("📜 История", "menu:history"), ("⚙️ Настройки", "menu:settings")])
        if deleted_pls:
            rows.append([(f"♻️ Восстановить плейлист ({len(deleted_pls)})", "menu:deleted_playlists")])
        return "\n".join(lines), _kb(rows)

    def _ignored_tracks(self) -> list[tuple[str, dict]]:
        tracks = (self._ledger().get("tracks") or {})
        items = [
            (str(tid), item)
            for tid, item in tracks.items()
            if item.get("status") == "ignored"
        ]
        items.sort(key=lambda pair: str(pair[1].get("ignored_at") or pair[1].get("lost_at") or ""), reverse=True)
        return items

    @staticmethod
    def _filter_stuck_tracks(stuck: list[tuple[str, dict]], filt: str) -> list[tuple[str, dict]]:
        if filt == "cover":
            return [(t, it) for t, it in stuck if it.get("status") == "missing_cover"]
        if filt == "quality":
            return [(t, it) for t, it in stuck if it.get("status") == "low_audio_quality"]
        if filt == "notfound":
            return [
                (t, it) for t, it in stuck
                if it.get("status") in ("source_not_found", "network_error", "failed", "preparation_failed", "missing_file")
            ]
        return stuck

    def render_queue(self, page: int = 0, filt: str = "all") -> tuple[str, dict]:
        stuck = self._stuck_tracks()
        ignored = self._ignored_tracks()
        if not stuck:
            rows_empty: list[list[tuple[str, str]]] = []
            if ignored:
                rows_empty.append([(f"🙈 Скрытые ({len(ignored)})", "ignored:0")])
            rows_empty.append([("◀️ Главное меню", "menu:home")])
            return (
                "<b>✅ Треков в очереди нет</b>\nВсе пропавшие треки уже восстановлены.",
                _kb(rows_empty),
            )
        if filt not in ("all", "cover", "quality", "notfound"):
            filt = "all"
        filtered = self._filter_stuck_tracks(stuck, filt)
        if not filtered and filt != "all":
            filt = "all"
            filtered = stuck

        per_page = 8
        total_pages = max(1, (len(filtered) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        chunk = filtered[page * per_page : (page + 1) * per_page]

        rows: list[list[tuple[str, str]]] = []
        counts = {
            "cover": len(self._filter_stuck_tracks(stuck, "cover")),
            "quality": len(self._filter_stuck_tracks(stuck, "quality")),
            "notfound": len(self._filter_stuck_tracks(stuck, "notfound")),
        }
        non_empty_cats = sum(1 for c in counts.values() if c > 0)
        if non_empty_cats >= 2 or len(stuck) > per_page:
            f_row: list[tuple[str, str]] = [
                (("• " if filt == "all" else "") + f"Все ({len(stuck)})", "queue:all:0"),
            ]
            if counts["cover"]:
                f_row.append((("• " if filt == "cover" else "") + f"🖼 {counts['cover']}", "queue:cover:0"))
            if counts["quality"]:
                f_row.append((("• " if filt == "quality" else "") + f"🎧 {counts['quality']}", "queue:quality:0"))
            if counts["notfound"]:
                f_row.append((("• " if filt == "notfound" else "") + f"🔎 {counts['notfound']}", "queue:notfound:0"))
            rows.append(f_row)

        for tid, item in chunk:
            label = _shorten(f"{item.get('artist') or ''} – {item.get('title') or tid}", 32)
            rows.append([(f"⚠️ {label}", f"track:{tid}")])

        if total_pages > 1:
            nav: list[tuple[str, str]] = []
            if page > 0:
                nav.append(("⬅️ Назад", f"queue:{filt}:{page - 1}"))
            if page + 1 < total_pages:
                nav.append(("Вперед ➡️", f"queue:{filt}:{page + 1}"))
            if nav:
                rows.append(nav)

        if ignored:
            rows.append([("🔁 Повторить поиск", "act:restore"), (f"🙈 Скрытые ({len(ignored)})", "ignored:0")])
            rows.append([("◀️ Главное меню", "menu:home")])
        else:
            rows.append([("🔁 Повторить поиск", "act:restore"), ("◀️ Главное меню", "menu:home")])

        page_suffix = f" · стр. {page + 1}/{total_pages}" if total_pages > 1 else ""
        text = (
            f"<b>📋 Требуют внимания ({len(filtered)})</b>{page_suffix}\n"
            "Выбери трек, чтобы послушать найденный вариант, отправить ссылку/аудиофайл или пропустить его."
        )
        return text, _kb(rows)

    def render_ignored(self, page: int = 0) -> tuple[str, dict]:
        ignored = self._ignored_tracks()
        if not ignored:
            return (
                "<b>🙈 Скрытых треков нет</b>",
                _kb([[("📋 Требуют внимания", "menu:queue"), ("◀️ Главное меню", "menu:home")]]),
            )
        per_page = 6
        total_pages = max(1, (len(ignored) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        chunk = ignored[page * per_page : (page + 1) * per_page]
        rows: list[list[tuple[str, str]]] = []
        for tid, item in chunk:
            label = _shorten(f"{item.get('artist') or ''} – {item.get('title') or tid}", 34)
            rows.append([(f"↩️ {label}", f"unignore:{tid}")])
        if total_pages > 1:
            nav: list[tuple[str, str]] = []
            if page > 0:
                nav.append(("⬅️ Назад", f"ignored:{page - 1}"))
            if page + 1 < total_pages:
                nav.append(("Вперед ➡️", f"ignored:{page + 1}"))
            if nav:
                rows.append(nav)
        rows.append([("📋 Требуют внимания", "menu:queue"), ("◀️ Главное меню", "menu:home")])
        page_suffix = f" · стр. {page + 1}/{total_pages}" if total_pages > 1 else ""
        text = (
            f"<b>🙈 Скрытые треки ({len(ignored)})</b>{page_suffix}\n"
            "Нажми на трек, чтобы вернуть его обратно в очередь восстановления."
        )
        return text, _kb(rows)

    def render_track_card(self, tid: str) -> tuple[str, dict]:
        item = (self._ledger().get("tracks") or {}).get(tid) or {}
        if not item:
            return "Трек не найден в журнале.", _kb([[("◀️ Главное меню", "menu:home")]])
        name = f"{item.get('artist') or ''} – {item.get('title') or tid}".strip(" –")
        err = item.get("last_error") or _short_problem_tag(item)
        dests = [
            d.get("title") or d.get("id")
            for d in (item.get("destinations") or {}).values()
            if d.get("kind") in ("likes", "owned_playlist")
        ]
        lines = [
            f"<b>{html.escape(name)}</b>",
            f"ID: <code>{html.escape(tid)}</code>",
        ]
        if dests:
            lines.append(f"Плейлисты: {html.escape(', '.join(dests[:4]))}")
        lines.append(f"Статус: <i>{html.escape(str(err))}</i>")

        rows: list[list[tuple[str, str]]] = []
        if item.get("status") in ("ready", "copy_ready"):
            rows.append([("⬆️ Записать в плейлисты", f"act:apply_one:{tid}")])
        if item.get("status") == "missing_cover":
            rows.append([("🖼 Отправить обложку", f"coverpick:{tid}")])
        preview = item.get("preview_file")
        preview_src = item.get("preview_source_file")
        if preview and Path(preview).is_file():
            rows.append([("🎧 Послушать найденный вариант", f"send_preview:{tid}")])
        if (preview_src and Path(preview_src).is_file()) or (preview and Path(preview).is_file()):
            rows.append([("✅ Загрузить этот вариант", f"approve_preview:{tid}")])
        if item.get("status") in ("source_not_found", "low_audio_quality", "failed", "preparation_failed", "missing_file"):
            rows.append([("🔎 Показать варианты (топ-3)", f"cands:{tid}")])
        rows.append([("🔗 Ссылка или аудиофайл", f"linkpick:{tid}"), ("🔁 Повторить поиск", f"act:restore_one:{tid}")])
        if item.get("status") != "missing_cover":
            rows.append([("🖼 Своя обложка", f"coverpick:{tid}"), ("🙈 Не восстанавливать", f"ignore:{tid}")])
            rows.append([("◀️ Назад", "menu:queue")])
        else:
            rows.append([("🙈 Не восстанавливать", f"ignore:{tid}"), ("◀️ Назад", "menu:queue")])
        return "\n".join(lines), _kb(rows)

    def render_history(self, page: int = 0) -> tuple[str, dict]:
        events: list[tuple[str, str]] = []
        for tid, item in (self._ledger().get("tracks") or {}).items():
            name = _shorten(f"{item.get('artist') or ''} – {item.get('title') or tid}", 42)
            if item.get("upgraded_to_yandex_at"):
                events.append((
                    str(item["upgraded_to_yandex_at"]),
                    f"• {html.escape(self._format_human_dt(item['upgraded_to_yandex_at']))} · {html.escape(name)} (заменен на оригинал Яндекса)",
                ))
            elif item.get("status") == "restored" and item.get("restored_at"):
                orig = ORIGIN_NAMES.get(str(item.get("source_origin") or ""), "")
                suffix = f" ({orig})" if orig else ""
                events.append((
                    str(item["restored_at"]),
                    f"• {html.escape(self._format_human_dt(item['restored_at']))} · {html.escape(name)}{html.escape(suffix)}",
                ))
            elif item.get("status") == "ignored":
                ts = str(item.get("ignored_at") or item.get("lost_at") or "")
                events.append((ts, f"• {html.escape(name)} (пропущен вручную)"))
        events.sort(key=lambda pair: pair[0], reverse=True)
        per_page = 10
        total_pages = max(1, (len(events) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        chunk = events[page * per_page : (page + 1) * per_page]

        page_suffix = f" · стр. {page + 1}/{total_pages}" if total_pages > 1 else ""
        lines = [f"<b>📜 История последних событий ({len(events)})</b>{page_suffix}", ""]
        if chunk:
            lines.extend(line for _, line in chunk)
        else:
            lines.append("Пока событий не было.")

        rows: list[list[tuple[str, str]]] = []
        if total_pages > 1:
            nav: list[tuple[str, str]] = []
            if page > 0:
                nav.append(("⬅️ Назад", f"history:{page - 1}"))
            if page + 1 < total_pages:
                nav.append(("Вперед ➡️", f"history:{page + 1}"))
            if nav:
                rows.append(nav)
        ignored = self._ignored_tracks()
        if ignored:
            rows.append([(f"🙈 Скрытые ({len(ignored)})", "ignored:0"), ("◀️ Главное меню", "menu:home")])
        else:
            rows.append([("◀️ Главное меню", "menu:home")])
        return "\n".join(lines), _kb(rows)

    def render_diagnostics(self) -> tuple[str, dict]:
        from .os_scheduler import is_scheduler_installed

        cfg = self._cfg()
        last_run = self._last_run()
        sched_status = self._sched_status()
        ledger = self._ledger()
        tracks_led = (ledger.get("tracks") or {}).values()
        restored_n = sum(1 for t in tracks_led if t.get("status") == "restored")
        stuck_n = len(self._stuck_tracks())
        ignored_n = len(self._ignored_tracks())
        counts = last_run.get("counts") or {}

        try:
            ytdlp_ver = importlib.metadata.version("yt-dlp")
        except importlib.metadata.PackageNotFoundError:
            ytdlp_ver = "не установлен"

        token_ok = not self._token_needs_login()
        try:
            sched_installed = bool(is_scheduler_installed())
        except Exception:
            sched_installed = False

        cookies_browser = str(cfg.get("youtube_cookies_browser") or "").strip()
        if YOUTUBE_COOKIES_FILE.is_file():
            cookies_str = "файл .local/youtube-cookies.txt"
        elif cookies_browser:
            cookies_str = f"браузер ({cookies_browser})"
        else:
            cookies_str = "выкл"

        cache_bytes = 0
        if self.queue_dir.is_dir():
            for p in self.queue_dir.rglob("*"):
                if p.is_file():
                    try:
                        cache_bytes += p.stat().st_size
                    except OSError:
                        pass
        cache_mb = cache_bytes / (1024 * 1024)

        _, tz_label = configured_timezone(self.config_path)
        sched_hhmm = f"{int(cfg.get('schedule_hour', 18)):02d}:{int(cfg.get('schedule_minute', 0)):02d}"
        last_checked = self._format_human_dt(last_run.get("updated_at"))
        last_sched_dec = str(sched_status.get("decision") or "нет данных")

        lines = [
            "<b>🩺 Диагностика Vault</b>",
            "",
            f"Python: <code>{html.escape(sys.version.split()[0])}</code> · yt-dlp: <code>{html.escape(ytdlp_ver)}</code>",
            f"Токен Яндекса: {'✅ активен' if token_ok else '❌ нужен вход'}",
            f"Расписание ОС: {'✅ установлено' if sched_installed else '⚠️ не установлено'} ({html.escape(sched_hhmm)}, {html.escape(tz_label)})",
            f"Последний запуск планировщика: <code>{html.escape(last_sched_dec)}</code>",
            f"Последняя проверка: {html.escape(last_checked)}",
            f"YouTube cookies: {html.escape(cookies_str)}",
            f"Кэш restore-queue: {cache_mb:.1f} МБ",
        ]
        if counts:
            lines.append(
                f"База: доступно {counts.get('present', 0)}, серых {counts.get('unavailable', 0)} · "
                f"восстановлено {restored_n}, в очереди {stuck_n}, скрыто {ignored_n}"
            )
        kb = _kb([
            [("📄 Прислать отчет HTML", "act:send_report")],
            [("🔄 Проверить сейчас", "act:update"), ("◀️ Настройки", "menu:settings")],
        ])
        return "\n".join(lines), kb

    def render_settings(self) -> tuple[str, dict]:
        from .telegram_notify import NOTIFY_LEVEL_LABELS, effective_notify_level

        cfg = self._cfg()
        tz_val = str(cfg.get("timezone") or "").strip()
        tz_short = next((label for code, label in TIMEZONE_CHOICES if code == tz_val), tz_val or "Системный")
        sched = f"{int(cfg.get('schedule_hour', 18)):02d}:{int(cfg.get('schedule_minute', 0)):02d}"
        cookies = str(cfg.get("youtube_cookies_browser") or "").strip() or "выкл"
        retry_days = int(cfg.get("retry_not_found_days", 3))
        auto_on = bool(cfg.get("auto_restore_real_playlists"))
        auto_cb = "set:toggle:auto_restore_real_playlists" if auto_on else "menu:auto_preview"
        level = effective_notify_level(cfg)
        level_label = NOTIFY_LEVEL_LABELS.get(level, level)
        text = "<b>⚙️ Настройки Vault</b>\nВсе изменения сохраняются сразу."
        kb = _kb([
            [(f"Автовосстановление: {_on_off(auto_on)}", auto_cb)],
            [(f"⏰ Время: {sched}", "menu:time"), (f"🌍 Пояс: {tz_short}", "menu:tz")],
            [(f"🔁 Замена на оригинал: {_on_off(bool(cfg.get('upgrade_ugc_to_yandex_catalog', True)))}", "set:toggle:upgrade_ugc_to_yandex_catalog")],
            [(f"⏳ Повтор поиска: {retry_days} дн.", "set:cycle:retry"), (f"🍪 YouTube: {cookies}", "set:cycle:cookies")],
            [(f"🧹 Очистка MP3: {_on_off(bool(cfg.get('cleanup_after_restore', True)))}", "set:toggle:cleanup_after_restore"),
             (f"📦 yt-dlp: {_on_off(bool(cfg.get('auto_update_ytdlp', True)))}", "set:toggle:auto_update_ytdlp")],
            [(f"🔔 Уведомления: {level_label}", "set:cycle:notify_level")],
            [("🩺 Диагностика", "menu:diag"), ("📄 Отчет HTML", "act:send_report")],
            [("🔑 Обновить токен Яндекса", "act:yandex_login"), ("❓ Помощь", "menu:help")],
            [("◀️ Главное меню", "menu:home")],
        ])
        return text, kb

    def render_auto_preview(self) -> tuple[str, dict]:
        from .pipeline import build_dry_run_summary

        state = self._catalog_state()
        if not state:
            plan_text = "Каталог еще не собран. После включения автовосстановления Vault будет автоматически восстанавливать новые пропавшие треки."
        else:
            plan = build_dry_run_summary(state, self.library_dir, self.queue_dir, ledger=self._ledger())
            plan_text = plan["text"]
        text = (
            "<b>🧪 Пробный прогон перед включением автовосстановления</b>\n\n"
            f"{html.escape(plan_text)}"
        )
        return text, _kb([
            [("✅ Включить автовосстановление", "set:toggle:auto_restore_real_playlists")],
            [("◀️ Назад в настройки", "menu:settings")],
        ])

    def render_time_picker(self) -> tuple[str, dict]:
        cfg = self._cfg()
        cur = int(cfg.get("schedule_hour", 18))
        rows = [
            [("‹", "set:hour_delta:-1"), (f"{cur:02d}:00", "noop"), ("›", "set:hour_delta:1")],
            [("◀️ Назад в настройки", "menu:settings")],
        ]
        return "<b>⏰ Время ежедневной проверки</b>\nИспользуй стрелки для выбора часа (±1 ч).", _kb(rows)

    def render_deleted_playlists(self) -> tuple[str, dict]:
        from .pipeline import list_deleted_playlists

        deleted = list_deleted_playlists(self._catalog_state(), self._ledger())
        if not deleted:
            return (
                "<b>♻️ Удаленных плейлистов нет</b>\nВсе личные плейлисты на месте.",
                _kb([[("◀️ Главное меню", "menu:home")]]),
            )
        rows: list[list[tuple[str, str]]] = []
        for pl in deleted[:8]:
            label = _shorten(f"{pl['title']} ({pl['track_count']} тр.)", 36)
            rows.append([(f"♻️ {label}", f"delpl_confirm:{pl['playlist_id']}")])
        rows.append([("◀️ Главное меню", "menu:home")])
        return (
            "<b>♻️ Восстановление удаленных плейлистов</b>\n"
            "Выбери плейлист, чтобы пересоздать его из последнего снимка медиатеки.",
            _kb(rows),
        )

    def render_tz_picker(self) -> tuple[str, dict]:
        cfg = self._cfg()
        cur = str(cfg.get("timezone") or "").strip()
        rows: list[list[tuple[str, str]]] = []
        pair: list[tuple[str, str]] = []
        for idx, (code, label) in enumerate(TIMEZONE_CHOICES):
            mark = "• " if code == cur else ""
            pair.append((f"{mark}{label}", f"set:tz:{idx}"))
            if len(pair) == 2:
                rows.append(pair)
                pair = []
        if pair:
            rows.append(pair)
        rows.append([("◀️ Назад в настройки", "menu:settings")])
        return "<b>🌍 Выбери часовой пояс</b>", _kb(rows)

    def render_gray_list(self, page: int = 0) -> tuple[str, dict]:
        from .pipeline import list_existing_unavailable
        state = self._catalog_state()
        if not state:
            return "Каталог еще не собран. Сначала нажми «Проверить сейчас».", _kb([[("◀️ Главное меню", "menu:home")]])
        items = list_existing_unavailable(state, ledger=self._ledger())
        if not items:
            return "Ранее пропавших треков в медиатеке не найдено.", _kb([[("◀️ Главное меню", "menu:home")]])
        per_page = 6
        total_pages = max(1, (len(items) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        chunk = items[page * per_page : (page + 1) * per_page]
        rows: list[list[tuple[str, str]]] = []
        for tr in chunk:
            label = _shorten(f"{tr.get('artist') or ''} – {tr.get('title') or tr['track_id']}", 36)
            rows.append([(f"🎵 {label}", f"graypick:{tr['track_id']}")])
        nav: list[tuple[str, str]] = []
        if page > 0:
            nav.append(("⬅️ Назад", f"gray:{page - 1}"))
        if page + 1 < total_pages:
            nav.append(("Вперед ➡️", f"gray:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([(f"▶️ Восстановить все ({len(items)})", "gray_all_confirm")])
        rows.append([("◀️ Главное меню", "menu:home")])
        text = (
            f"<b>📂 Ранее пропавшие треки ({len(items)})</b> · стр. {page + 1}/{total_pages}\n"
            "Треки, которые стали недоступны в твоей медиатеке еще до установки Vault. "
            "Нажми на любой, чтобы восстановить его."
        )
        return text, _kb(rows)

    def render_help(self) -> tuple[str, dict]:
        text = (
            "<b>❓ Справка</b>\n\n"
            "<b>🔄 Проверить сейчас</b>\n"
            "Сверяет медиатеку в Яндекс Музыке и запускает восстановление новых пропавших треков.\n\n"
            "<b>📋 Требуют внимания</b>\n"
            "Здесь собраны треки, которые не нашлись автоматически или отсеялись по качеству. "
            "Открой карточку трека, чтобы прослушать вариант, отправить ссылку (YouTube, SoundCloud, Bandcamp) "
            "либо переслать готовый MP3/FLAC файл.\n\n"
            "<b>📂 Ранее пропавшие</b>\n"
            "Треки, которые пропали еще до установки Vault. Любой можно восстановить отдельно или все сразу.\n\n"
            "<b>📜 История</b>\n"
            "Последние восстановления и замены UGC-копий обратно на официальные оригиналы Яндекса.\n\n"
            "<b>⚙️ Настройки</b>\n"
            "Автовосстановление (с пробным прогоном), время проверки, часовой пояс, уровни уведомлений, cookies YouTube и обновление токена."
        )
        return text, _kb([[("◀️ Главное меню", "menu:home")]])

    def _clear_awaiting(self) -> None:
        def _clean(st: dict) -> dict:
            st.pop("awaiting_link_track_id", None)
            st.pop("awaiting_cover_track_id", None)
            return st
        self._update_tg_state(_clean)

    def _start_yandex_login_flow(self) -> None:
        with self._login_lock:
            if self._login_active:
                self.api.send_message(self.chat_id, "Вход в Яндекс уже запущен. Подтверди код по ссылке выше.")
                return
            self._login_active = True
        try:
            code = self.login_starter()
        except Exception as exc:
            with self._login_lock:
                self._login_active = False
            self.api.send_message(self.chat_id, f"Не удалось получить код входа Яндекса: {html.escape(str(exc))}")
            return

        verify_url = str(code["verification_url"])
        user_code = str(code["user_code"])
        msg = (
            "<b>🔑 Вход в Яндекс Музыку</b>\n\n"
            f"1. Открой ссылку кнопкой ниже\n"
            f"2. Введи код: <code>{html.escape(user_code)}</code>\n"
            "3. Подтверди вход в свой аккаунт.\n\n"
            "Жду подтверждения (до 5 минут)..."
        )
        kb = _kb([[{"text": "🌐 Открыть страницу входа", "url": verify_url}]])
        progress_mid = self._send_progress(msg, kb)

        def _wait_worker():
            try:
                token = self.login_poller(code)
                status = Yandex(token).result("/account/status")
                account = (status.get("account") or {}) if isinstance(status, dict) else {}
                uid = account.get("uid")
                if not uid:
                    raise ApiError("Не удалось подтвердить аккаунт Яндекса.")
                dump_json(self.token_path, {"access_token": token})
                # Clear stale 401 alert in scheduler-status.json if present.
                sched = self._sched_status()
                if sched.get("exit_code") == 41 or sched.get("last_error_alert"):
                    sched["exit_code"] = 0
                    sched["consecutive_failures"] = 0
                    sched.pop("last_error_alert", None)
                    dump_json(self.sched_status_path, sched)
                login_name = str(account.get("login") or uid)
                self._finish_progress(
                    progress_mid,
                    f"✅ Вход выполнен ({html.escape(login_name)}). Токен Яндекс Музыки обновлен.",
                    _kb([[("🔄 Проверить сейчас", "act:update"), ("◀️ Главное меню", "menu:home")]]),
                )
            except Exception as exc:
                self._finish_progress(
                    progress_mid,
                    f"Вход не завершен: {html.escape(str(exc))}",
                    _kb([[("🔑 Повторить вход", "act:yandex_login"), ("◀️ Главное меню", "menu:home")]]),
                )
            finally:
                with self._login_lock:
                    self._login_active = False

        if self.wait_background:
            _wait_worker()
        else:
            threading.Thread(target=_wait_worker, daemon=True, name="tg-yandex-login").start()

    def _send_progress(self, text: str, kb: dict | None = None) -> int | None:
        if hasattr(self.api, "send_message_returning_id"):
            mid = self.api.send_message_returning_id(self.chat_id, text, kb)
            if mid is not None:
                return mid
        self.api.send_message(self.chat_id, text, kb)
        return None

    def _finish_progress(self, msg_id: int | None, text: str, kb: dict) -> None:
        if msg_id is not None:
            if self.api.edit_message(self.chat_id, int(msg_id), text, kb):
                return
        self.api.send_message(self.chat_id, text, kb)

    def _format_live_progress(self, op_label: str, info: dict) -> str:
        kind = info.get("kind")
        if kind == "restore":
            idx = max(1, int(info.get("index") or 1))
            total = max(idx, int(info.get("total") or idx))
            restored = info.get("restored") or []
            ready = info.get("ready") or []
            failed = info.get("failed") or []
            completed = len(restored) + len(ready) + len(failed)
            pct = max(0, min(100, int(round(100 * completed / total)))) if total else 0
            filled = max(0, min(10, int(round(10 * completed / total)))) if total else 0
            bar = "▓" * filled + "░" * (10 - filled)
            track = _shorten(str(info.get("track") or ""), 48)
            stage = str(info.get("stage") or "Обработка…")

            lines = [f"<b>⏳ {html.escape(op_label.capitalize())}</b>"]
            if total > 1:
                lines.append(f"Трек {idx} из {total} · <code>{bar}</code> {pct}%")
            if track:
                lines.append(f"Сейчас: <b>{html.escape(track)}</b>")
            lines.append(f"Этап: {html.escape(stage)}")
            if restored or ready or failed:
                stats = []
                if restored:
                    stats.append(f"✅ восстановлено: {len(restored)}")
                if ready:
                    stats.append(f"📦 подготовлено: {len(ready)}")
                if failed:
                    stats.append(f"⚠️ не найдено: {len(failed)}")
                lines.append("")
                lines.append(" · ".join(stats))
                recent = restored[-3:] if restored else ready[-3:]
                for name in recent:
                    lines.append(f"• {html.escape(_shorten(name, 44))}")
            return "\n".join(lines)

        stage = str(info.get("stage") or "Работаю…")
        return f"<b>⏳ {html.escape(op_label.capitalize())}</b>\nЭтап: {html.escape(stage)}"

    def _run_long_action(
        self,
        op_label: str,
        progress_text: str,
        worker_fn,
        *,
        cb_id: str = "",
        msg_id: int | None = None,
        toast: str = "",
    ) -> None:
        """Run a long operation without blocking the poll loop, live-editing one single progress message."""
        with self._op_lock:
            if self._active_op is not None:
                busy_msg = f"⏳ Сейчас уже выполняется: {self._active_op}. Дождись завершения."
                if cb_id:
                    self.api.answer_callback(cb_id, busy_msg)
                else:
                    self.api.send_message(self.chat_id, busy_msg)
                return
            self._active_op = op_label

        if cb_id:
            self.api.answer_callback(cb_id, toast or f"Запускаю: {op_label}...")

        target_mid = msg_id
        if target_mid is not None:
            if not self.api.edit_message(self.chat_id, int(target_mid), progress_text, None):
                target_mid = self._send_progress(progress_text, None)
        else:
            target_mid = self._send_progress(progress_text, None)

        last_edit = [time.monotonic()]
        last_text = [progress_text]
        last_completed = [-1]

        def _progress_cb(info: dict) -> None:
            if target_mid is None:
                return
            rendered = self._format_live_progress(op_label, info)
            if rendered == last_text[0]:
                return
            now_m = time.monotonic()
            completed = len(info.get("restored") or []) + len(info.get("ready") or []) + len(info.get("failed") or [])
            # Always flush immediately when a track completes; throttle intermediate stage updates to ~1.8s.
            if completed == last_completed[0] and (now_m - last_edit[0]) < 1.8:
                return
            last_edit[0] = now_m
            last_text[0] = rendered
            last_completed[0] = completed
            self.api.edit_message(self.chat_id, int(target_mid), rendered, None)

        def _runner():
            try:
                try:
                    params = inspect.signature(worker_fn).parameters
                    wants_cb = len(params) >= 1
                except (TypeError, ValueError):
                    wants_cb = False
                final_text, final_kb = worker_fn(_progress_cb) if wants_cb else worker_fn()
                self._finish_progress(target_mid, final_text, final_kb)
            except Exception as exc:
                logger.exception("Ошибка фоновой операции '%s': %s", op_label, exc)
                self._finish_progress(
                    target_mid,
                    f"⚠️ Ошибка ({html.escape(op_label)}): {html.escape(str(exc))}",
                    _kb([[("◀️ Главное меню", "menu:home")]]),
                )
            finally:
                with self._op_lock:
                    self._active_op = None

        if self.wait_background:
            _runner()
        else:
            threading.Thread(target=_runner, daemon=True, name="tg-vault-op").start()

    def _show(self, cb_id: str, msg_id: int | None, text: str, kb: dict, toast: str = "") -> None:
        if cb_id:
            self.api.answer_callback(cb_id, toast)
        if msg_id is not None:
            if not self.api.edit_message(self.chat_id, int(msg_id), text, kb):
                self.api.send_message(self.chat_id, text, kb)
        else:
            self.api.send_message(self.chat_id, text, kb)

    # --- Callback handlers (dispatch table) ---

    def _cb_noop(self, cb_id, msg_id, data):
        if cb_id:
            self.api.answer_callback(cb_id, "")

    def _cb_menu_home(self, cb_id, msg_id, data):
        self._clear_awaiting()
        self._show(cb_id, msg_id, *self.render_home())

    def _cb_menu_queue(self, cb_id, msg_id, data):
        self._clear_awaiting()
        self._show(cb_id, msg_id, *self.render_queue())

    def _cb_menu_history(self, cb_id, msg_id, data):
        self._clear_awaiting()
        self._show(cb_id, msg_id, *self.render_history())

    def _cb_menu_settings(self, cb_id, msg_id, data):
        self._clear_awaiting()
        self._show(cb_id, msg_id, *self.render_settings())

    def _cb_menu_auto_preview(self, cb_id, msg_id, data):
        self._show(cb_id, msg_id, *self.render_auto_preview())

    def _cb_menu_time(self, cb_id, msg_id, data):
        self._show(cb_id, msg_id, *self.render_time_picker())

    def _cb_menu_tz(self, cb_id, msg_id, data):
        self._show(cb_id, msg_id, *self.render_tz_picker())

    def _cb_menu_help(self, cb_id, msg_id, data):
        self._clear_awaiting()
        self._show(cb_id, msg_id, *self.render_help())

    def _cb_menu_diag(self, cb_id, msg_id, data):
        self._clear_awaiting()
        self._show(cb_id, msg_id, *self.render_diagnostics())

    def _cb_send_report(self, cb_id, msg_id, data):
        missing_path = self.reports_dir / MISSING_REPORT_NAME
        catalog_path = self.reports_dir / CATALOG_REPORT_NAME
        target = missing_path if missing_path.is_file() else (catalog_path if catalog_path.is_file() else None)
        if target is None:
            if cb_id:
                self.api.answer_callback(cb_id, "HTML-отчет еще не создан. Сначала запусти проверку.")
            return
        if cb_id:
            self.api.answer_callback(cb_id, "Отправляю HTML-отчет...")
        ok = self.api.send_document(
            self.chat_id,
            target,
            caption=f"<b>📄 Отчет Vault</b> ({html.escape(target.name)})",
        )
        if not ok:
            self.api.send_message(self.chat_id, "Не удалось отправить HTML-отчет в Telegram.")

    def _cb_menu_deleted_playlists(self, cb_id, msg_id, data):
        self._clear_awaiting()
        self._show(cb_id, msg_id, *self.render_deleted_playlists())

    def _cb_queue_page(self, cb_id, msg_id, data):
        parts = data.split(":")
        filt = parts[1] if len(parts) > 1 else "all"
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        self._show(cb_id, msg_id, *self.render_queue(page=page, filt=filt))

    def _cb_history_page(self, cb_id, msg_id, data):
        raw = data.split(":", 1)[1]
        page = int(raw) if raw.isdigit() else 0
        self._show(cb_id, msg_id, *self.render_history(page=page))

    def _cb_ignored_page(self, cb_id, msg_id, data):
        raw = data.split(":", 1)[1]
        page = int(raw) if raw.isdigit() else 0
        self._show(cb_id, msg_id, *self.render_ignored(page=page))

    def _cb_find_candidates(self, cb_id, msg_id, data):
        tid = base_id(data.split(":", 1)[1])
        item = (self._ledger().get("tracks") or {}).get(tid) or {}
        cat_meta = ((self._catalog_state().get("tracks") or {}).get(tid) or {}).get("metadata") or {}
        if not item and not cat_meta:
            self._cb_stale(cb_id, msg_id, data)
            return
        source_meta = {
            "track_id": tid,
            "title": item.get("raw_title") or item.get("title") or cat_meta.get("title") or "",
            "version": item.get("version") or cat_meta.get("version") or "",
            "artists": item.get("artists") or cat_meta.get("artists") or ([item["artist"]] if item.get("artist") else []),
            "album": item.get("album") or cat_meta.get("album") or "",
            "duration_ms": item.get("duration_ms") or cat_meta.get("duration_ms"),
        }
        name = f"{item.get('artist') or ', '.join(source_meta['artists'])} – {item.get('title') or source_meta['title'] or tid}".strip(" –")

        def _work():
            cands = self.candidate_finder(source_meta) or []
            if not cands:
                return (
                    f"<b>🔎 Варианты для {html.escape(name)}</b>\n\n"
                    "Подходящих вариантов на SoundCloud и YouTube не нашлось. "
                    "Можно отправить прямую ссылку или готовый MP3/FLAC файл вручную.",
                    _kb([
                        [("🔗 Ссылка или аудиофайл", f"linkpick:{tid}")],
                        [("◀️ К треку", f"track:{tid}")],
                    ]),
                )

            def _save_cands(st: dict) -> dict:
                cache = dict(st.get("candidates") or {})
                cache[tid] = cands[:3]
                if len(cache) > 30:
                    for old_k in list(cache.keys())[:-30]:
                        cache.pop(old_k, None)
                st["candidates"] = cache
                return st

            self._update_tg_state(_save_cands)

            lines = [f"<b>🔎 Ближайшие варианты для {html.escape(name)}</b>", ""]
            pick_row: list[tuple[str, str]] = []
            for idx, cand in enumerate(cands[:3], 1):
                plat = "SoundCloud" if cand.get("platform") == "soundcloud" else "YouTube"
                dur_s = int(round(float(cand.get("duration_s") or 0)))
                dur_fmt = f"{dur_s // 60}:{dur_s % 60:02d}" if dur_s > 0 else "?:??"
                ctitle = _shorten(str(cand.get("title") or "Без названия"), 54)
                uploader = _shorten(str(cand.get("uploader") or ""), 28)
                url = str(cand.get("url") or "")
                up_note = f" · {html.escape(uploader)}" if uploader else ""
                lines.append(
                    f"{idx}. <a href=\"{html.escape(url)}\">{html.escape(ctitle)}</a>\n"
                    f"   {plat} · {dur_fmt}{up_note}"
                )
                pick_row.append((f"✅ Выбрать #{idx}", f"pickcand:{tid}:{idx - 1}"))
            lines.append("\nНажми кнопку ниже, чтобы скачать выбранный вариант и добавить его в плейлисты.")
            kb = _kb([
                pick_row,
                [("🔗 Своя ссылка", f"linkpick:{tid}"), ("◀️ К треку", f"track:{tid}")],
            ])
            return "\n".join(lines), kb

        self._run_long_action(
            f"поиск вариантов для {tid}",
            f"⏳ Ищу ближайшие варианты на SoundCloud и YouTube для <b>{html.escape(name)}</b>…",
            _work,
            cb_id=cb_id,
            msg_id=msg_id,
            toast="Ищу варианты...",
        )

    def _cb_pick_candidate(self, cb_id, msg_id, data):
        parts = data.split(":")
        if len(parts) != 3 or not parts[2].isdigit():
            self._cb_stale(cb_id, msg_id, data)
            return
        tid = base_id(parts[1])
        idx = int(parts[2])
        cands = (self._tg_state().get("candidates") or {}).get(tid) or []
        if not (0 <= idx < len(cands)):
            self._cb_stale(cb_id, msg_id, data)
            return
        chosen = cands[idx]
        url = str(chosen.get("url") or "").strip()
        if not url:
            self._cb_stale(cb_id, msg_id, data)
            return
        save_manual_source(tid, url, skip_quality_check=False, library_dir=self.library_dir)
        if self.inside_monitor:
            if cb_id:
                self.api.answer_callback(cb_id, "Вариант выбран, загрузится в текущем запуске")
            return
        self._cb_apply_one(cb_id, msg_id, f"act:apply_one:{tid}")

    def _cb_track(self, cb_id, msg_id, data):
        tid = base_id(data.split(":", 1)[1])
        self._show(cb_id, msg_id, *self.render_track_card(tid))

    def _cb_gray_all_confirm(self, cb_id, msg_id, data):
        from .pipeline import list_existing_unavailable
        items = list_existing_unavailable(self._catalog_state(), ledger=self._ledger())
        if not items:
            self._show(cb_id, msg_id, "Ранее пропавших треков для восстановления не осталось.", _kb([[("◀️ Главное меню", "menu:home")]]))
            return
        text = (
            f"<b>Восстановить все ранее пропавшие треки ({len(items)})?</b>\n\n"
            "Программа проверит каждый трек, найдет лучший вариант, соберет теги с обложкой и добавит в реальные плейлисты. "
            "Это займет пару минут, результат появится в этом сообщении."
        )
        self._show(cb_id, msg_id, text, _kb([
            [("✅ Да, добавить в плейлисты", "act:restore_gray_all")],
            [("◀️ Отмена", "gray:0")],
        ]))

    def _cb_restore_gray_all(self, cb_id, msg_id, data):
        if self.inside_monitor:
            if cb_id:
                self.api.answer_callback(cb_id, "Восстановление уже выполняется в текущем запуске.")
            return
        from .pipeline import list_existing_unavailable
        count = len(list_existing_unavailable(self._catalog_state(), ledger=self._ledger()))

        def _work(progress_cb):
            _, summary = self._call_restore_runner(
                None,
                include_existing=True,
                apply_writes=True,
                force_retry=True,
                progress_cb=progress_cb,
            )
            stuck = self._stuck_tracks()
            kb_rows: list[list[tuple[str, str]]] = []
            if stuck:
                kb_rows.append([(f"📋 Требуют внимания ({len(stuck)})", "menu:queue")])
            kb_rows.append([("📜 История", "menu:history"), ("◀️ Главное меню", "menu:home")])
            return html.escape(summary), _kb(kb_rows)

        self._run_long_action(
            "массовое восстановление",
            f"⏳ Восстанавливаю ранее пропавшие треки ({count})…",
            _work,
            cb_id=cb_id,
            msg_id=msg_id,
            toast="Запускаю массовое восстановление...",
        )

    def _cb_gray_page(self, cb_id, msg_id, data):
        raw = data.split(":", 1)[1]
        page = int(raw) if raw.isdigit() else 0
        self._show(cb_id, msg_id, *self.render_gray_list(page))

    def _cb_gray_pick(self, cb_id, msg_id, data):
        tid = base_id(data.split(":", 1)[1])
        track = (self._catalog_state().get("tracks") or {}).get(tid) or {}
        meta = track.get("metadata") or {}
        label = f"{', '.join(meta.get('artists') or [])} – {meta.get('title') or tid}".strip(" –")
        text = f"<b>Восстановить трек?</b>\n{html.escape(label)}\nID: <code>{html.escape(tid)}</code>"
        kb = _kb([
            [("▶️ Восстановить в плейлисты", f"act:apply_one:{tid}")],
            [("🔗 Ссылка или аудиофайл", f"linkpick:{tid}")],
            [("🙈 Скрыть из списка", f"ignore:{tid}"), ("◀️ К списку", "gray:0")],
        ])
        self._show(cb_id, msg_id, text, kb)

    def _cb_link_pick(self, cb_id, msg_id, data):
        tid = base_id(data.split(":", 1)[1])
        def _set_link(st: dict) -> dict:
            st["awaiting_link_track_id"] = tid
            st.pop("awaiting_cover_track_id", None)
            return st
        self._update_tg_state(_set_link)
        text = (
            f"Отправь ссылку (YouTube, SoundCloud, Bandcamp), аудиофайл (MP3/FLAC) или фото обложки "
            f"для трека ID <code>{html.escape(tid)}</code>.\n"
            "Если нужно пропустить проверку качества ссылки, допиши <code>force</code> после адреса."
        )
        self._show(cb_id, msg_id, text, _kb([[("❌ Отмена", "menu:home")]]), "Жду ссылку, файл или обложку")

    def _cb_cover_pick(self, cb_id, msg_id, data):
        tid = base_id(data.split(":", 1)[1])
        def _set_cover(st: dict) -> dict:
            st["awaiting_cover_track_id"] = tid
            st.pop("awaiting_link_track_id", None)
            return st
        self._update_tg_state(_set_cover)
        text = (
            f"Отправь фото обложки (картинкой или файлом JPG/PNG/WebP) "
            f"для трека ID <code>{html.escape(tid)}</code>."
        )
        self._show(cb_id, msg_id, text, _kb([[("❌ Отмена", "menu:home")]]), "Жду фото обложки")

    def _cb_ignore(self, cb_id, msg_id, data):
        from .pipeline import _is_inside_dir, mutate_ledger_track

        tid = base_id(data.split(":", 1)[1])
        cat_state = self._catalog_state()
        account_uid = str(self._ledger().get("account_uid") or cat_state.get("account_uid") or "")
        cat_meta = ((cat_state.get("tracks") or {}).get(tid) or {}).get("metadata") or {}
        queue_root = self.queue_dir.resolve()

        def _mutate(tracks: dict, track_id: str) -> None:
            entry = tracks.get(track_id)
            if entry is None:
                entry = {
                    "source_track_id": track_id,
                    "title": cat_meta.get("title") or track_id,
                    "artist": ", ".join(cat_meta.get("artists") or []),
                }
                tracks[track_id] = entry
            entry["status"] = "ignored"
            entry["ignored_at"] = now()
            for field in ("preview_file", "preview_source_file"):
                fpath = entry.get(field)
                if fpath:
                    target = Path(fpath)
                    if _is_inside_dir(target, queue_root):
                        target.unlink(missing_ok=True)
                    entry[field] = ""

        mutate_ledger_track(self.queue_dir, account_uid, tid, _mutate)
        self._show(
            cb_id,
            msg_id,
            f"Трек ID <code>{html.escape(tid)}</code> скрыт и больше не будет предлагаться.",
            _kb([[("↩️ Вернуть", f"unignore:{tid}"), ("◀️ Главное меню", "menu:home")]]),
            "Трек скрыт",
        )

    def _cb_unignore(self, cb_id, msg_id, data):
        from .pipeline import mutate_ledger_track

        tid = base_id(data.split(":", 1)[1])
        account_uid = str(self._ledger().get("account_uid") or self._catalog_state().get("account_uid") or "")

        def _mutate(tracks: dict, track_id: str) -> None:
            entry = tracks.get(track_id)
            if entry is not None and entry.get("status") == "ignored":
                entry["status"] = "pending"
                entry["unignored_at"] = now()
                entry.pop("ignored_at", None)
                entry.pop("next_retry_at", None)

        mutate_ledger_track(self.queue_dir, account_uid, tid, _mutate)
        self._show(cb_id, msg_id, *self.render_track_card(tid), toast="Возвращен в очередь")

    def _cb_send_preview(self, cb_id, msg_id, data):
        tid = base_id(data.split(":", 1)[1])
        item = (self._ledger().get("tracks") or {}).get(tid) or {}
        preview = item.get("preview_file")
        if preview and Path(preview).is_file():
            if cb_id:
                self.api.answer_callback(cb_id, "Отправляю аудио...")
            q = item.get("audio_quality") or {}
            score = q.get("quality_score")
            name = f"{item.get('artist') or ''} – {item.get('title') or tid}".strip(" –")
            caption = f"<b>Предпрослушка:</b> {html.escape(name)}" + (f"\nОценка качества: {score}/100" if score is not None else "")
            kb = _kb([
                [("✅ Загрузить этот вариант", f"approve_preview:{tid}")],
                [("🔗 Своя ссылка или файл", f"linkpick:{tid}"), ("🙈 Не восстанавливать", f"ignore:{tid}")],
            ])
            self.api.send_audio(
                self.chat_id,
                Path(preview),
                caption=caption,
                title=str(item.get("title") or tid),
                performer=str(item.get("artist") or ""),
                reply_markup=kb,
            )
        else:
            if cb_id:
                self.api.answer_callback(cb_id, "Файл предпрослушки не найден")

    def _cb_approve_preview(self, cb_id, msg_id, data):
        tid = base_id(data.split(":", 1)[1])
        item = (self._ledger().get("tracks") or {}).get(tid) or {}
        # Prefer original un-reencoded rejected source file over 192k Telegram preview MP3!
        orig_src = item.get("preview_source_file")
        preview = item.get("preview_file")
        chosen = orig_src if (orig_src and Path(orig_src).is_file()) else preview
        if not chosen or not Path(chosen).is_file():
            if cb_id:
                self.api.answer_callback(cb_id, "Файл варианта уже удален")
            return
        save_manual_file(tid, Path(chosen), skip_quality_check=True, library_dir=self.library_dir)
        if self.inside_monitor:
            if cb_id:
                self.api.answer_callback(cb_id, "Вариант одобрен, загрузится в текущем запуске")
            return

        def _work(progress_cb):
            ok, summary = self._call_restore_runner(tid, apply_writes=True, force_retry=True, progress_cb=progress_cb)
            rows: list[list[tuple[str, str]]] = []
            item = (self._ledger().get("tracks") or {}).get(tid) or {}
            if not ok and item and item.get("status") not in ("restored", "available_again", "ignored"):
                rows.append([("📋 Открыть карточку трека", f"track:{tid}")])
            rows.append([("◀️ Главное меню", "menu:home")])
            return html.escape(summary), _kb(rows)

        self._run_long_action(
            f"загрузка трека {tid}",
            f"⏳ Загружаю выбранный вариант для трека ID <code>{html.escape(tid)}</code>…",
            _work,
            cb_id=cb_id,
            msg_id=msg_id,
            toast="Загружаю выбранный вариант...",
        )

    def _cb_yandex_login(self, cb_id, msg_id, data):
        if cb_id:
            self.api.answer_callback(cb_id, "Запрашиваю код входа...")
        self._start_yandex_login_flow()

    def _cb_set_toggle(self, cb_id, msg_id, data):
        key = data.split(":", 2)[2]
        allowed = {
            "auto_restore_real_playlists",
            "upgrade_ugc_to_yandex_catalog",
            "cleanup_after_restore",
            "auto_update_ytdlp",
            "telegram_enabled",
        }
        if key not in allowed:
            self._cb_stale(cb_id, msg_id, data)
            return
        cur = bool(self._cfg().get(key, False))
        patch = {key: not cur}
        if key == "telegram_enabled":
            patch["telegram_notify_level"] = "all" if not cur else "off"
        self._save_cfg(patch)
        self._show(cb_id, msg_id, *self.render_settings(), toast=f"Сохранено: {_on_off(not cur)}")

    def _cb_cycle_retry(self, cb_id, msg_id, data):
        cur = int(self._cfg().get("retry_not_found_days", 3))
        nxt = RETRY_CYCLE[(RETRY_CYCLE.index(cur) + 1) % len(RETRY_CYCLE)] if cur in RETRY_CYCLE else 3
        self._save_cfg({"retry_not_found_days": nxt})
        self._show(cb_id, msg_id, *self.render_settings(), toast=f"Пауза повтора: {nxt} дн.")

    def _cb_cycle_cookies(self, cb_id, msg_id, data):
        cur = str(self._cfg().get("youtube_cookies_browser") or "").strip().lower()
        nxt = COOKIES_CYCLE[(COOKIES_CYCLE.index(cur) + 1) % len(COOKIES_CYCLE)] if cur in COOKIES_CYCLE else ""
        self._save_cfg({"youtube_cookies_browser": nxt})
        self._show(cb_id, msg_id, *self.render_settings(), toast=f"YouTube cookies: {nxt or 'выкл'}")

    def _cb_cycle_notify_level(self, cb_id, msg_id, data):
        from .telegram_notify import NOTIFY_LEVEL_LABELS, NOTIFY_LEVELS, effective_notify_level

        cur = effective_notify_level(self._cfg())
        nxt = NOTIFY_LEVELS[(NOTIFY_LEVELS.index(cur) + 1) % len(NOTIFY_LEVELS)] if cur in NOTIFY_LEVELS else "all"
        self._save_cfg({
            "telegram_notify_level": nxt,
            "telegram_enabled": nxt != "off",
        })
        self._show(cb_id, msg_id, *self.render_settings(), toast=f"Уведомления: {NOTIFY_LEVEL_LABELS[nxt]}")

    def _sync_scheduler_note(self) -> str:
        try:
            synced = bool(self.scheduler_sync_fn())
        except Exception as exc:
            logger.warning("Ошибка синхронизации расписания ОС: %s", exc)
            synced = False
        return " (расписание ОС обновлено)" if synced else ""

    def _cb_set_hour_delta(self, cb_id, msg_id, data):
        raw_delta = data.split(":", 2)[2]
        try:
            delta = int(raw_delta)
        except ValueError:
            self._cb_stale(cb_id, msg_id, data)
            return
        cur = int(self._cfg().get("schedule_hour", 18))
        h = (cur + delta) % 24
        self._save_cfg({"schedule_hour": h, "schedule_minute": 0})
        note = self._sync_scheduler_note()
        self._show(cb_id, msg_id, *self.render_time_picker(), toast=f"Время проверки: {h:02d}:00{note}")

    def _cb_set_hour(self, cb_id, msg_id, data):
        raw_h = data.split(":", 2)[2]
        if not raw_h.isdigit():
            self._cb_stale(cb_id, msg_id, data)
            return
        h = max(0, min(23, int(raw_h)))
        self._save_cfg({"schedule_hour": h, "schedule_minute": 0})
        note = self._sync_scheduler_note()
        self._show(cb_id, msg_id, *self.render_settings(), toast=f"Время проверки: {h:02d}:00{note}")

    def _cb_set_tz(self, cb_id, msg_id, data):
        raw_idx = data.split(":", 2)[2]
        if not (raw_idx.isdigit() and 0 <= int(raw_idx) < len(TIMEZONE_CHOICES)):
            self._cb_stale(cb_id, msg_id, data)
            return
        code, label = TIMEZONE_CHOICES[int(raw_idx)]
        self._save_cfg({"timezone": code})
        note = self._sync_scheduler_note()
        self._show(cb_id, msg_id, *self.render_settings(), toast=f"Пояс: {label}{note}")

    def _cb_update(self, cb_id, msg_id, data):
        if self.inside_monitor:
            if cb_id:
                self.api.answer_callback(cb_id, "Проверка уже выполняется прямо сейчас.")
            return

        def _work(progress_cb):
            _, summary = self._call_update_runner(progress_cb=progress_cb)
            body, kb = self.render_home()
            return f"{html.escape(summary)}\n\n{body}", kb

        self._run_long_action(
            "проверка медиатеки",
            "⏳ Проверяю медиатеку и пропавшие треки…",
            _work,
            cb_id=cb_id,
            msg_id=msg_id,
            toast="Запускаю проверку...",
        )

    def _cb_restore_queue(self, cb_id, msg_id, data):
        if self.inside_monitor:
            if cb_id:
                self.api.answer_callback(cb_id, "Восстановление уже идет в текущем запуске.")
            return
        count = len(self._stuck_tracks())

        def _work(progress_cb):
            # Respect auto_restore_real_playlists (read-only if OFF) and retry cooldowns!
            _, summary = self._call_restore_runner(
                None,
                apply_writes=None,
                force_retry=False,
                progress_cb=progress_cb,
            )
            stuck = self._stuck_tracks()
            kb_rows: list[list[tuple[str, str]]] = []
            if stuck:
                kb_rows.append([(f"📋 Требуют внимания ({len(stuck)})", "menu:queue"), ("◀️ Главное меню", "menu:home")])
            else:
                kb_rows.append([("📜 История", "menu:history"), ("◀️ Главное меню", "menu:home")])
            return html.escape(summary), _kb(kb_rows)

        self._run_long_action(
            "повтор поиска очереди",
            f"⏳ Повторяю поиск для очереди ({count})…",
            _work,
            cb_id=cb_id,
            msg_id=msg_id,
            toast="Повторяю поиск...",
        )

    def _cb_restore_one(self, cb_id, msg_id, data):
        tid = base_id(data.split(":", 2)[2])
        if self.inside_monitor:
            if cb_id:
                self.api.answer_callback(cb_id, "Конвейер уже запущен, трек проверится сейчас.")
            return

        def _work(progress_cb):
            _, summary = self._call_restore_runner(tid, apply_writes=None, force_retry=True, progress_cb=progress_cb)
            item = (self._ledger().get("tracks") or {}).get(tid) or {}
            rows: list[list[tuple[str, str]]] = []
            if item.get("status") in ("ready", "copy_ready") and not self._cfg().get("auto_restore_real_playlists"):
                rows.append([("⬆️ Записать в плейлисты", f"act:apply_one:{tid}")])
            rows.append([("◀️ Главное меню", "menu:home")])
            return html.escape(summary), _kb(rows)

        self._run_long_action(
            f"поиск трека {tid}",
            f"⏳ Ищу и проверяю трек ID <code>{html.escape(tid)}</code>…",
            _work,
            cb_id=cb_id,
            msg_id=msg_id,
            toast=f"Ищу трек {tid}...",
        )

    def _cb_apply_one(self, cb_id, msg_id, data):
        tid = base_id(data.split(":", 2)[2])
        if self.inside_monitor:
            if cb_id:
                self.api.answer_callback(cb_id, "Конвейер уже выполняется.")
            return

        def _work(progress_cb):
            ok, summary = self._call_restore_runner(tid, apply_writes=True, force_retry=True, progress_cb=progress_cb)
            rows: list[list[tuple[str, str]]] = []
            item = (self._ledger().get("tracks") or {}).get(tid) or {}
            if not ok and item and item.get("status") not in ("restored", "available_again", "ignored"):
                rows.append([("📋 Открыть карточку трека", f"track:{tid}")])
            rows.append([("◀️ Главное меню", "menu:home")])
            return html.escape(summary), _kb(rows)

        self._run_long_action(
            f"восстановление трека {tid}",
            f"⏳ Восстанавливаю трек ID <code>{html.escape(tid)}</code> в плейлисты…",
            _work,
            cb_id=cb_id,
            msg_id=msg_id,
            toast=f"Восстанавливаю {tid}...",
        )

    def _cb_deleted_playlist_confirm(self, cb_id, msg_id, data):
        from .pipeline import list_deleted_playlists

        cid = data.split(":", 1)[1]
        deleted = list_deleted_playlists(self._catalog_state(), self._ledger())
        pl = next((p for p in deleted if p["playlist_id"] == cid), None)
        if not pl:
            self._cb_stale(cb_id, msg_id, data)
            return
        text = (
            f"<b>♻️ Пересоздать плейлист «{html.escape(pl['title'])}»?</b>\n\n"
            f"Будет создан новый плейлист в аккаунте с составом из последнего снимка ({pl['track_count']} тр., в исходном порядке)."
        )
        self._show(cb_id, msg_id, text, _kb([
            [("✅ Пересоздать плейлист", f"act:restore_playlist:{cid}")],
            [("◀️ Отмена", "menu:deleted_playlists")],
        ]))

    def _cb_restore_playlist(self, cb_id, msg_id, data):
        cid = data.split(":", 2)[2]
        if self.inside_monitor:
            if cb_id:
                self.api.answer_callback(cb_id, "Сейчас выполняется проверка, повтори позже.")
            return

        def _work():
            _, summary = self.playlist_restorer(cid)
            return html.escape(summary), _kb([[("◀️ Главное меню", "menu:home")]])

        self._run_long_action(
            f"восстановление плейлиста {cid}",
            "⏳ Пересоздаю плейлист из последнего снимка…",
            _work,
            cb_id=cb_id,
            msg_id=msg_id,
            toast="Пересоздаю плейлист...",
        )

    def _cb_stale(self, cb_id, msg_id, data):
        self._clear_awaiting()
        self._show(cb_id, msg_id, *self.render_home(), toast="Кнопка устарела, открываю меню")

    def handle_callback(self, cb: dict) -> None:
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or "")
        if chat_id != self.chat_id:
            return
        cb_id = str(cb.get("id") or "")
        msg_id = msg.get("message_id")
        data = str(cb.get("data") or "")

        handler = self._exact_handlers.get(data)
        if handler is not None:
            handler(cb_id, msg_id, data)
            return
        for prefix, fn in self._prefix_handlers:
            if data.startswith(prefix):
                fn(cb_id, msg_id, data)
                return
        self._cb_stale(cb_id, msg_id, data)

    def _extract_audio_attachment(self, message: dict) -> tuple[str, str] | None:
        audio = message.get("audio")
        if isinstance(audio, dict) and audio.get("file_id"):
            fname = str(audio.get("file_name") or "")
            ext = Path(fname).suffix.lower() if fname else ".mp3"
            return str(audio["file_id"]), ext if ext in AUDIO_EXTS else ".mp3"
        doc = message.get("document")
        if isinstance(doc, dict) and doc.get("file_id"):
            fname = str(doc.get("file_name") or "")
            mime = str(doc.get("mime_type") or "").lower()
            ext = Path(fname).suffix.lower() if fname else ""
            if ext in AUDIO_EXTS or mime.startswith("audio/"):
                return str(doc["file_id"]), ext if ext in AUDIO_EXTS else ".mp3"
        return None

    def _extract_image_attachment(self, message: dict) -> tuple[str, str] | None:
        photos = message.get("photo")
        if isinstance(photos, list) and photos:
            best = max(
                (p for p in photos if isinstance(p, dict) and p.get("file_id")),
                key=lambda p: int(p.get("file_size") or (int(p.get("width") or 0) * int(p.get("height") or 0))),
                default=None,
            )
            if best:
                return str(best["file_id"]), ".jpg"
        doc = message.get("document")
        if isinstance(doc, dict) and doc.get("file_id"):
            fname = str(doc.get("file_name") or "")
            mime = str(doc.get("mime_type") or "").lower()
            ext = Path(fname).suffix.lower() if fname else ""
            if ext in IMAGE_EXTS or mime.startswith("image/"):
                return str(doc["file_id"]), ext if ext in IMAGE_EXTS else ".jpg"
        return None

    def handle_message(self, message: dict) -> None:
        chat_id = str((message.get("chat") or {}).get("id") or "")
        if chat_id != self.chat_id:
            return

        known_ids = self._known_track_ids()
        known_filter = known_ids if known_ids else None

        # 0. Photo or image document -> bind as release cover!
        img_attachment = self._extract_image_attachment(message)
        if img_attachment:
            file_id, ext = img_attachment
            st = self._tg_state()
            awaiting_tid = str(st.get("awaiting_cover_track_id") or st.get("awaiting_link_track_id") or "")
            caption = str(message.get("caption") or "")
            reply_msg = message.get("reply_to_message") or {}
            reply_text = str(reply_msg.get("text") or reply_msg.get("caption") or "")
            tid = _extract_track_id_from_text(
                caption,
                default_track_id=awaiting_tid,
                reply_text=reply_text,
                known_ids=known_filter,
            )
            if not tid:
                # Zero-click convenience: if exactly one stuck track is waiting for a cover, bind to it automatically.
                missing_cover_tracks = [
                    (t, it) for t, it in self._stuck_tracks() if it.get("status") == "missing_cover"
                ]
                if len(missing_cover_tracks) == 1:
                    tid = missing_cover_tracks[0][0]
            if not tid:
                rows = [
                    [(f"🖼 {_shorten((it.get('artist') or '') + ' – ' + (it.get('title') or t), 34)}", f"coverpick:{t}")]
                    for t, it in self._stuck_tracks()[:6]
                ]
                rows.append([("📋 Требуют внимания", "menu:queue"), ("◀️ Главное меню", "menu:home")])
                self.api.send_message(
                    self.chat_id,
                    "Не понятно, к какому треку привязать эту обложку. "
                    "Выбери трек ниже и отправь фото еще раз, либо ответь фото на сообщение с ID трека.",
                    _kb(rows),
                )
                return
            if known_filter is not None and tid not in known_filter:
                self.api.send_message(
                    self.chat_id,
                    f"Трек ID <code>{html.escape(tid)}</code> не найден в каталоге или журнале восстановления.",
                    _kb([[("📋 Требуют внимания", "menu:queue"), ("◀️ Главное меню", "menu:home")]]),
                )
                return
            safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", tid)
            saved = self.api.download_file(
                file_id,
                self.library_dir,
                f"telegram_cover_{safe_id}",
                default_ext=ext,
                allowed_exts=IMAGE_EXTS,
            )
            if not saved:
                self.api.send_message(
                    self.chat_id,
                    "Не удалось скачать картинку обложки из Telegram.",
                    _kb([[("◀️ Главное меню", "menu:home")]]),
                )
                return
            save_manual_cover(tid, saved, library_dir=self.library_dir)
            self._clear_awaiting()
            item = (self._ledger().get("tracks") or {}).get(tid) or {}
            tname = f"{item.get('artist') or ''} – {item.get('title') or tid}".strip(" –")
            self.api.send_message(
                self.chat_id,
                f"✅ Обложка принята для трека <b>{html.escape(tname)}</b> (ID <code>{html.escape(tid)}</code>).\n"
                "Нажми кнопку ниже, чтобы собрать MP3 с этой обложкой и загрузить трек в плейлисты.",
                _kb([
                    [("▶️ Загрузить в плейлисты сейчас", f"act:apply_one:{tid}")],
                    [("◀️ Главное меню", "menu:home")],
                ]),
            )
            return

        # 1. Forwarded / uploaded audio file (MP3, FLAC, M4A, etc.)
        attachment = self._extract_audio_attachment(message)
        if attachment:
            file_id, ext = attachment
            st = self._tg_state()
            awaiting_tid = str(st.get("awaiting_link_track_id") or "")
            caption = str(message.get("caption") or "")
            reply_msg = message.get("reply_to_message") or {}
            reply_text = str(reply_msg.get("text") or reply_msg.get("caption") or "")
            tid = _extract_track_id_from_text(
                caption,
                default_track_id=awaiting_tid,
                reply_text=reply_text,
                known_ids=known_filter,
            )
            if not tid:
                self.api.send_message(
                    self.chat_id,
                    "Не понятно, к какому треку привязать этот аудиофайл. "
                    "Сначала выбери трек в «Требуют внимания» → «Ссылка или аудиофайл», либо укажи существующий ID трека в подписи (например, <code>ID 12345</code>).",
                    _kb([[("📋 Требуют внимания", "menu:queue"), ("◀️ Главное меню", "menu:home")]]),
                )
                return
            if known_filter is not None and tid not in known_filter:
                self.api.send_message(
                    self.chat_id,
                    f"Трек ID <code>{html.escape(tid)}</code> не найден в каталоге или журнале восстановления.",
                    _kb([[("📋 Требуют внимания", "menu:queue"), ("◀️ Главное меню", "menu:home")]]),
                )
                return
            safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", tid)
            saved = self.api.download_file(file_id, self.library_dir, f"telegram_{safe_id}", default_ext=ext)
            if not saved:
                self.api.send_message(
                    self.chat_id,
                    "Не удалось скачать аудиофайл из Telegram (максимум 20 МБ).",
                    _kb([[("◀️ Главное меню", "menu:home")]]),
                )
                return
            save_manual_file(tid, saved, skip_quality_check=True, library_dir=self.library_dir)
            self._clear_awaiting()
            self.api.send_message(
                self.chat_id,
                f"✅ Аудиофайл принят для трека ID <code>{html.escape(tid)}</code>.\n"
                "Нажми кнопку ниже, чтобы сразу собрать теги/обложку и загрузить его в плейлисты.",
                _kb([
                    [("▶️ Загрузить в плейлисты сейчас", f"act:apply_one:{tid}")],
                    [("◀️ Главное меню", "menu:home")],
                ]),
            )
            return

        text = str(message.get("text") or "").strip()
        if not text:
            return
        cmd = text.split()[0].split("@")[0].lower()
        if cmd in ("/start", "/menu"):
            self._clear_awaiting()
            body, kb = self.render_home()
            self.api.send_message(self.chat_id, body, kb)
            return
        if cmd == "/settings":
            self._clear_awaiting()
            body, kb = self.render_settings()
            self.api.send_message(self.chat_id, body, kb)
            return
        if cmd == "/history":
            self._clear_awaiting()
            body, kb = self.render_history()
            self.api.send_message(self.chat_id, body, kb)
            return
        if cmd == "/status":
            self._clear_awaiting()
            body, kb = self.render_queue()
            self.api.send_message(self.chat_id, body, kb)
            return
        if cmd == "/gray":
            self._clear_awaiting()
            body, kb = self.render_gray_list(0)
            self.api.send_message(self.chat_id, body, kb)
            return
        if cmd == "/help":
            self._clear_awaiting()
            body, kb = self.render_help()
            self.api.send_message(self.chat_id, body, kb)
            return
        if cmd == "/update":
            self._clear_awaiting()
            if self.inside_monitor:
                self.api.send_message(self.chat_id, "⏳ Проверка медиатеки уже выполняется прямо сейчас.")
                return

            def _work(progress_cb):
                _, summary = self._call_update_runner(progress_cb=progress_cb)
                body, kb = self.render_home()
                return f"{html.escape(summary)}\n\n{body}", kb

            self._run_long_action("проверка медиатеки", "⏳ Проверяю медиатеку и пропавшие треки…", _work)
            return

        st = self._tg_state()
        awaiting_cover_tid = str(st.get("awaiting_cover_track_id") or "")
        if awaiting_cover_tid:
            url_match = URL_RE.search(text)
            if url_match:
                cover_url = url_match.group(0).rstrip(".,);]")
                from .artwork import _validate_public_https_url
                try:
                    _validate_public_https_url(cover_url)
                except ValueError as exc:
                    self.api.send_message(
                        self.chat_id,
                        f"Неподходящая ссылка для обложки: {html.escape(str(exc))}\n"
                        "Отправь фото обложки или прямую HTTPS-ссылку на картинку, либо нажми Отмена.",
                        _kb([[("❌ Отмена", "menu:home")]]),
                    )
                    return
                save_manual_cover_url(awaiting_cover_tid, cover_url, library_dir=self.library_dir)
                self._clear_awaiting()
                self.api.send_message(
                    self.chat_id,
                    f"✅ Ссылка на обложку сохранена для трека ID <code>{html.escape(awaiting_cover_tid)}</code>.\n"
                    "Нажми кнопку ниже, чтобы собрать MP3 с этой обложкой и загрузить трек в плейлисты.",
                    _kb([
                        [("▶️ Загрузить в плейлисты сейчас", f"act:apply_one:{awaiting_cover_tid}")],
                        [("◀️ Главное меню", "menu:home")],
                    ]),
                )
                return
            self.api.send_message(
                self.chat_id,
                "Отправь фото обложки (JPG/PNG/WebP) или прямую HTTPS-ссылку на картинку, либо нажми Отмена.",
                _kb([[("❌ Отмена", "menu:home")]]),
            )
            return

        awaiting_tid = str(st.get("awaiting_link_track_id") or "")
        reply_msg = message.get("reply_to_message") or {}
        reply_text = str(reply_msg.get("text") or reply_msg.get("caption") or "")
        parsed = _parse_manual_link_text(
            text,
            default_track_id=awaiting_tid,
            reply_text=reply_text,
            known_ids=known_filter,
        )
        if parsed:
            tid, url, skip_q = parsed
            if known_filter is not None and tid not in known_filter:
                self.api.send_message(
                    self.chat_id,
                    f"Трек ID <code>{html.escape(tid)}</code> не найден в каталоге или журнале восстановления.",
                    _kb([[("📋 Требуют внимания", "menu:queue"), ("◀️ Главное меню", "menu:home")]]),
                )
                return
            save_manual_source(tid, url, skip_quality_check=skip_q, library_dir=self.library_dir)
            self._clear_awaiting()
            note = " (без проверки качества)" if skip_q else ""
            self.api.send_message(
                self.chat_id,
                f"✅ Ссылка сохранена для трека ID <code>{html.escape(tid)}</code>{note}.",
                _kb([
                    [("▶️ Загрузить в плейлисты сейчас", f"act:apply_one:{tid}")],
                    [("◀️ Главное меню", "menu:home")],
                ]),
            )
            return

        if awaiting_tid:
            self.api.send_message(
                self.chat_id,
                "Отправь ссылку вида <code>https://...</code> или перешли аудиофайл (MP3/FLAC), либо нажми Отмена.",
                _kb([[("❌ Отмена", "menu:home")]]),
            )
        else:
            body, kb = self.render_home()
            self.api.send_message(self.chat_id, body, kb)

    def process_updates(self, updates: list[dict]) -> int:
        st = self._tg_state()
        last_id = int(st.get("last_update_id") or 0)
        handled = 0
        for upd in updates:
            uid = int(upd.get("update_id") or 0)
            if uid <= last_id:
                continue
            last_id = uid
            self._update_tg_state(lambda cur, _uid=last_id: cur.__setitem__("last_update_id", max(int(cur.get("last_update_id") or 0), _uid)))
            if "callback_query" in upd:
                self.handle_callback(upd["callback_query"])
                handled += 1
            elif "message" in upd:
                self.handle_message(upd["message"])
                handled += 1
        return handled


def poll_once(
    *,
    config: dict | None = None,
    creds_path: Path = TELEGRAM_CREDS_FILE,
    tg_state_path: Path = TELEGRAM_STATE_FILE,
    config_path: Path = CONFIG_FILE,
    state_path: Path = STATE_FILE,
    queue_dir: Path = RESTORE_QUEUE_DIR,
    library_dir: Path = MANUAL_FILES_DIR,
    inside_monitor: bool = False,
) -> int:
    """Process any pending Telegram bot button taps or manual-link/audio messages without staying resident."""
    from .pipeline import load_restore_config
    from .platform_utils import file_lock
    from .telegram_notify import load_credentials

    cfg = config if config is not None else load_restore_config(config_path)
    creds = load_credentials(creds_path, cfg)
    if not creds:
        return 0
    lock_path = Path(tg_state_path).parent / ".telegram-bot.lock"
    try:
        with file_lock(lock_path):
            api = TelegramApi(creds[0])
            st = read_json(tg_state_path)
            offset = int(st["last_update_id"]) + 1 if st.get("last_update_id") else None
            updates = api.get_updates(offset=offset, timeout=0)
            if not updates:
                return 0
            ctrl = TelegramBotController(
                api,
                creds[1],
                config_path=config_path,
                state_path=state_path,
                queue_dir=queue_dir,
                library_dir=library_dir,
                tg_state_path=tg_state_path,
                inside_monitor=inside_monitor,
                wait_background=True,
            )
            return ctrl.process_updates(updates)
    except BlockingIOError:
        return 0


def run_bot_loop(
    *,
    creds_path: Path = TELEGRAM_CREDS_FILE,
    tg_state_path: Path = TELEGRAM_STATE_FILE,
    config_path: Path = CONFIG_FILE,
    state_path: Path = STATE_FILE,
    queue_dir: Path = RESTORE_QUEUE_DIR,
    library_dir: Path = MANUAL_FILES_DIR,
    send_welcome: bool = True,
) -> int:
    """Run interactive long-polling Telegram bot with inline buttons until Ctrl+C."""
    from .pipeline import load_restore_config
    from .platform_utils import file_lock
    from .telegram_notify import check_silence_alert, load_credentials

    configure_logging()
    cfg = load_restore_config(config_path)
    creds = load_credentials(creds_path, cfg)
    if not creds:
        logger.info("Telegram-бот не настроен; завершение с кодом 0 без перезапуска.")
        print("Сначала настрой Telegram-бота: python3 -m ymexport telegram --setup")
        return 0
    lock_path = Path(tg_state_path).parent / ".telegram-bot.lock"
    try:
        with file_lock(lock_path):
            api = TelegramApi(creds[0])
            api.set_commands()
            ctrl = TelegramBotController(
                api,
                creds[1],
                config_path=config_path,
                state_path=state_path,
                queue_dir=queue_dir,
                library_dir=library_dir,
                tg_state_path=tg_state_path,
            )
            if send_welcome:
                body, kb = ctrl.render_home()
                api.send_message(creds[1], body, kb)
            logger.info("Интерактивный Telegram-бот запущен.")
            print("Интерактивный Telegram-бот запущен (Ctrl+C для выхода).")
            backoff = 2
            last_silence_check = 0.0
            last_run_path = Path(state_path).parent / "last-run.json"
            while True:
                try:
                    now_mono = time.monotonic()
                    if now_mono - last_silence_check >= 3600.0:
                        last_silence_check = now_mono
                        try:
                            check_silence_alert(
                                last_run_path=last_run_path,
                                config=load_restore_config(config_path),
                                creds_path=creds_path,
                                state_path=tg_state_path,
                            )
                        except Exception as exc:
                            logger.warning("Ошибка проверки сигнала молчания: %s", exc)
                    st = read_json(tg_state_path)
                    offset = int(st["last_update_id"]) + 1 if st.get("last_update_id") else None
                    updates = api.get_updates(offset=offset, timeout=25, raise_on_error=True)
                    backoff = 2
                    if updates:
                        ctrl.process_updates(updates)
                    else:
                        time.sleep(0.5)
                except KeyboardInterrupt:
                    logger.info("Telegram-бот остановлен пользователем.")
                    print("\nTelegram-бот остановлен.")
                    return 0
                except TelegramApiError as exc:
                    if exc.status == 401:
                        logger.error("Токен Telegram-бота отклонен (HTTP 401: %s). Останавливаю цикл опроса.", exc.description)
                        print(f"Токен Telegram-бота недействителен (401): {exc.description}")
                        return 0
                    if exc.status == 409:
                        logger.error("Конфликт опроса Telegram (HTTP 409: %s) – другой процесс уже читает getUpdates. Выход.", exc.description)
                        print(f"Конфликт опроса Telegram (409): {exc.description}")
                        return 0
                    if exc.status == 429 and exc.retry_after:
                        wait_s = max(1, min(120, int(exc.retry_after)))
                        logger.warning("Telegram 429 Too Many Requests: жду %d с.", wait_s)
                        time.sleep(wait_s)
                        continue
                    logger.warning("Ошибка Telegram API (%s), повтор через %d с: %s", exc.status, backoff, exc.description)
                    time.sleep(backoff)
                    backoff = min(60, backoff * 2)
                except Exception as exc:
                    logger.warning("Ошибка цикла бота (повтор через %d с): %s", backoff, exc)
                    print(f"Ошибка цикла бота (повтор через {backoff} с): {exc}", flush=True)
                    time.sleep(backoff)
                    backoff = min(60, backoff * 2)
    except BlockingIOError:
        logger.info("Telegram-бот уже запущен в другом процессе.")
        print("Telegram-бот уже запущен в другом процессе.")
        return 0
