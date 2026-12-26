"""Interactive inline-keyboard Telegram bot for Vault."""
from __future__ import annotations

import html
import json
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

from .archive import now
from .exporter import base_id
from .paths import (
    CONFIG_FILE,
    MANUAL_FILES_DIR,
    RESTORE_QUEUE_DIR,
    SCHEDULER_STATUS_FILE,
    STATE_FILE,
    TELEGRAM_CREDS_FILE,
    TELEGRAM_STATE_FILE,
    TOKEN_FILE,
    configured_timezone,
)
from .transport import ApiError, Http, Yandex, dump_json, poll_device_login, start_device_login

URL_RE = re.compile(r"https?://\S+", re.I)
TRACK_ID_MSG_RE = re.compile(r"(?:^|\bID\s*[:#]?\s*)(\d{3,})", re.I)
AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus", ".aac", ".aiff"}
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

    def call(self, method: str, payload: dict | None = None, *, timeout: int = 20) -> dict | None:
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read(1024 * 1024))
                return data if isinstance(data, dict) else None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None

    def send_message(self, chat_id: str, text: str, reply_markup: dict | None = None) -> bool:
        payload: dict = {
            "chat_id": str(chat_id),
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        res = self.call("sendMessage", payload)
        return bool(res and res.get("ok"))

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
        return bool(res and res.get("ok"))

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

    def download_file(self, file_id: str, dest_dir: Path, filename_stem: str, default_ext: str = ".mp3") -> Path | None:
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
        ext = Path(file_path).suffix.lower()
        if ext not in AUDIO_EXTS:
            ext = default_ext if default_ext in AUDIO_EXTS else ".mp3"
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

    def get_updates(self, *, offset: int | None = None, timeout: int = 0) -> list[dict]:
        payload: dict = {"limit": 50, "timeout": int(timeout), "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = int(offset)
        res = self.call("getUpdates", payload, timeout=max(20, int(timeout) + 15))
        if not res or not res.get("ok"):
            return []
        items = res.get("result")
        return items if isinstance(items, list) else []

    def set_commands(self) -> bool:
        return bool(self.call("setMyCommands", {
            "commands": [
                {"command": "menu", "description": "Главное меню"},
                {"command": "history", "description": "История последних событий"},
                {"command": "settings", "description": "Настройки Vault"},
                {"command": "update", "description": "Проверить медиатеку сейчас"},
                {"command": "gray", "description": "Ранее пропавшие треки"},
                {"command": "help", "description": "Справка"},
            ]
        }))


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def save_manual_source(
    track_id: str,
    url: str,
    *,
    skip_quality_check: bool = False,
    library_dir: Path = MANUAL_FILES_DIR,
) -> Path:
    """Persist a manual track URL into data/manual-files/manual-sources.json."""
    library_dir = Path(library_dir)
    library_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = library_dir / "manual-sources.json"
    data = _read_json(path)
    tid = base_id(track_id.strip())
    if skip_quality_check:
        data[tid] = {"url": url.strip(), "cover_url": "", "skip_quality_check": True}
    else:
        data[tid] = url.strip()
    dump_json(path, data)
    return path


def save_manual_file(
    track_id: str,
    file_path: Path,
    *,
    skip_quality_check: bool = True,
    library_dir: Path = MANUAL_FILES_DIR,
) -> Path:
    """Bind a local audio file (e.g. forwarded via Telegram or approved preview) to a track ID."""
    library_dir = Path(library_dir)
    library_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = library_dir / "manual-sources.json"
    data = _read_json(path)
    tid = base_id(track_id.strip())
    data[tid] = {"file": str(Path(file_path).resolve()), "cover_url": "", "skip_quality_check": bool(skip_quality_check)}
    dump_json(path, data)
    return path


def _parse_manual_link_text(text: str, *, default_track_id: str = "", reply_text: str = "") -> tuple[str, str, bool] | None:
    """Extract (track_id, url, skip_quality_check) from a direct message or reply."""
    url_match = URL_RE.search(text or "")
    if not url_match:
        return None
    url = url_match.group(0).rstrip(".,);]")
    skip_q = bool(re.search(r"\b(force|skip)\b", text or "", re.I))
    before = (text or "")[:url_match.start()].strip()
    id_match = re.search(r"\b(\d{3,})\b", before)
    tid = id_match.group(1) if id_match else ""
    if not tid and default_track_id:
        tid = default_track_id
    if not tid and reply_text:
        m = TRACK_ID_MSG_RE.search(reply_text)
        if m:
            tid = m.group(1)
    if not tid:
        return None
    return base_id(tid), url, skip_q


def _extract_track_id_from_text(text: str, *, default_track_id: str = "", reply_text: str = "") -> str:
    m = re.search(r"\b(\d{3,})\b", text or "")
    if m:
        return base_id(m.group(1))
    if default_track_id:
        return base_id(default_track_id)
    if reply_text:
        rm = TRACK_ID_MSG_RE.search(reply_text)
        if rm:
            return base_id(rm.group(1))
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
        update_runner=None,
        restore_runner=None,
        scheduler_sync_fn=None,
        login_starter=None,
        login_poller=None,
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
        self.update_runner = update_runner or self._default_update_runner
        self.restore_runner = restore_runner or self._default_restore_runner
        self.scheduler_sync_fn = scheduler_sync_fn or self._default_scheduler_sync
        self.login_starter = login_starter or (lambda: start_device_login(Http()))
        self.login_poller = login_poller or (lambda code: poll_device_login(Http(), code, max_wait=300.0))
        self._login_lock = threading.Lock()
        self._login_active = False
        self._bulk_lock = threading.Lock()
        self._bulk_active = False

    def _cfg(self) -> dict:
        from .pipeline import load_restore_config
        return load_restore_config(self.config_path)

    def _save_cfg(self, patch: dict) -> dict:
        from .pipeline import save_restore_config
        return save_restore_config({**self._cfg(), **patch}, self.config_path)

    def _tg_state(self) -> dict:
        data = _read_json(self.tg_state_path)
        data.setdefault("schema", 1)
        data.setdefault("tracks", {})
        return data

    def _save_tg_state(self, state: dict) -> None:
        state["updated_at"] = now()
        dump_json(self.tg_state_path, state)

    def _ledger(self) -> dict:
        return _read_json(self.queue_dir / "restore-state.json")

    def _save_ledger(self, ledger: dict) -> None:
        ledger["updated_at"] = now()
        dump_json(self.queue_dir / "restore-state.json", ledger)

    def _catalog_state(self) -> dict:
        return _read_json(self.state_path)

    def _last_run(self) -> dict:
        return _read_json(self.state_path.parent / "last-run.json")

    def _sched_status(self) -> dict:
        return _read_json(self.sched_status_path)

    def _default_scheduler_sync(self) -> bool:
        from .os_scheduler import sync_scheduler_if_installed
        return sync_scheduler_if_installed()

    def _default_update_runner(self) -> tuple[bool, str]:
        from .monitor import main as monitor_main
        rc = monitor_main([])
        if rc == 0:
            return True, "Проверка завершена."
        if rc == 41:
            return False, "Нужно заново войти в Яндекс Музыку. Нажми «Войти в Яндекс» в главном меню."
        return False, f"Проверка завершилась с кодом {rc}. Подробности в data/monitoring/scheduled-run.log."

    def _default_restore_runner(self, track_id: str | None = None, *, include_existing: bool = False) -> tuple[bool, str]:
        from .restore import main as restore_main
        argv = ["--apply", "--force-retry"]
        if include_existing:
            argv.append("--include-existing-unavailable")
        if track_id:
            argv += ["--track-id", str(track_id)]
        try:
            rc = restore_main(argv)
            if rc == 0:
                if track_id:
                    item = (self._ledger().get("tracks") or {}).get(str(track_id)) or {}
                    st = item.get("status")
                    if st == "restored":
                        return True, f"✅ Трек {item.get('artist', '')} – {item.get('title', track_id)} восстановлен."
                    err = item.get("last_error") or _short_problem_tag(item)
                    return False, f"Трек {track_id}: {err}"
                if include_existing:
                    stuck = len(self._stuck_tracks())
                    if stuck:
                        return True, f"Массовое восстановление завершено. Требуют внимания: {stuck}."
                    return True, "✅ Массовое восстановление завершено. Все найденные треки добавлены в плейлисты."
                return True, "Восстановление завершено."
            return False, f"Восстановление завершилось с кодом {rc}."
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            return (code == 0), ("Готово." if code == 0 else "Не удалось выполнить восстановление. Проверь токен и каталог.")

    def _format_human_dt(self, iso_value: str | None) -> str:
        if not iso_value:
            return "еще не запускалась"
        try:
            tz, _ = configured_timezone(self.config_path)
            dt = datetime.fromisoformat(iso_value).astimezone(tz)
            today = datetime.now(tz).date()
            days_diff = (today - dt.date()).days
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
        has_token = self.token_path.is_file() and bool(_read_json(self.token_path).get("access_token"))
        if not has_token:
            return True
        sched = self._sched_status()
        return sched.get("exit_code") == 41

    def render_home(self) -> tuple[str, dict]:
        cfg = self._cfg()
        needs_login = self._token_needs_login()
        sched = f"{int(cfg.get('schedule_hour', 18)):02d}:{int(cfg.get('schedule_minute', 0)):02d}"
        last_run = self._last_run()
        sched_status = self._sched_status()
        stuck = self._stuck_tracks()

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

        lines.append("")
        if last_run.get("updated_at"):
            checked = self._format_human_dt(last_run.get("updated_at"))
            lines.append(f"Проверено {html.escape(checked)} · следующая в <b>{html.escape(sched)}</b>")
        else:
            lines.append(f"Проверка еще не запускалась · расписание в <b>{html.escape(sched)}</b>")
        auto_str = "включено" if cfg.get("auto_restore_real_playlists") else "выключено"
        lines.append(f"Автовосстановление {auto_str}")

        rows: list[list[tuple[str, str]]] = []
        if needs_login:
            rows.append([("🔑 Войти в Яндекс", "act:yandex_login")])
        if stuck:
            rows.append([(f"📋 Требуют внимания ({len(stuck)})", "menu:queue"), ("🔄 Проверить сейчас", "act:update")])
            rows.append([("🔗 Восстановить вручную", "menu:links"), ("📜 История", "menu:history")])
        else:
            rows.append([("🔄 Проверить сейчас", "act:update"), ("📜 История", "menu:history")])
            rows.append([("🔗 Восстановить вручную", "menu:links"), ("📂 Ранее пропавшие", "gray:0")])
        if stuck:
            rows.append([("📂 Ранее пропавшие", "gray:0"), ("⚙️ Настройки", "menu:settings")])
            rows.append([("❓ Помощь", "menu:help")])
        else:
            rows.append([("⚙️ Настройки", "menu:settings"), ("❓ Помощь", "menu:help")])
        return "\n".join(lines), _kb(rows)

    def render_queue(self) -> tuple[str, dict]:
        stuck = self._stuck_tracks()
        if not stuck:
            return (
                "<b>✅ Треков в очереди нет</b>\nВсе пропавшие треки уже восстановлены.",
                _kb([[("◀️ Главное меню", "menu:home")]]),
            )
        rows: list[list[tuple[str, str]]] = []
        for tid, item in stuck[:10]:
            label = _shorten(f"{item.get('artist') or ''} – {item.get('title') or tid}", 32)
            rows.append([(f"⚠️ {label}", f"track:{tid}")])
        rows.append([("🔁 Повторить все", "act:restore"), ("◀️ Главное меню", "menu:home")])
        text = (
            f"<b>📋 Требуют внимания ({len(stuck)})</b>\n"
            "Выбери трек, чтобы послушать вариант, скинуть ссылку/аудиофайл или пропустить его."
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
        preview = item.get("preview_file")
        if preview and Path(preview).is_file():
            rows.append([("🎧 Послушать найденный вариант", f"send_preview:{tid}")])
            rows.append([("✅ Загрузить этот вариант", f"approve_preview:{tid}")])
        rows.append([("🔗 Ссылка или аудиофайл", f"linkpick:{tid}"), ("🔁 Повторить поиск", f"act:restore_one:{tid}")])
        rows.append([("🙈 Не восстанавливать", f"ignore:{tid}"), ("◀️ Назад", "menu:queue")])
        return "\n".join(lines), _kb(rows)

    def render_history(self) -> tuple[str, dict]:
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
        lines = ["<b>📜 История последних событий</b>", ""]
        if events:
            lines.extend(line for _, line in events[:10])
        else:
            lines.append("Пока событий не было.")
        return "\n".join(lines), _kb([[("◀️ Главное меню", "menu:home")]])

    def render_settings(self) -> tuple[str, dict]:
        cfg = self._cfg()
        tz_val = str(cfg.get("timezone") or "").strip()
        tz_short = next((label for code, label in TIMEZONE_CHOICES if code == tz_val), tz_val or "Системный")
        sched = f"{int(cfg.get('schedule_hour', 18)):02d}:{int(cfg.get('schedule_minute', 0)):02d}"
        cookies = str(cfg.get("youtube_cookies_browser") or "").strip() or "выкл"
        retry_days = int(cfg.get("retry_not_found_days", 3))
        text = "<b>⚙️ Настройки Vault</b>\nВсе изменения сохраняются сразу."
        kb = _kb([
            [(f"Автовосстановление: {_on_off(bool(cfg.get('auto_restore_real_playlists')))}", "set:toggle:auto_restore_real_playlists")],
            [(f"⏰ Время: {sched}", "menu:time"), (f"🌍 Пояс: {tz_short}", "menu:tz")],
            [(f"🔁 Замена на оригинал: {_on_off(bool(cfg.get('upgrade_ugc_to_yandex_catalog', True)))}", "set:toggle:upgrade_ugc_to_yandex_catalog")],
            [(f"⏳ Повтор поиска: {retry_days} дн.", "set:cycle:retry"), (f"🍪 YouTube: {cookies}", "set:cycle:cookies")],
            [(f"🧹 Очистка MP3: {_on_off(bool(cfg.get('cleanup_after_restore', True)))}", "set:toggle:cleanup_after_restore"),
             (f"📦 yt-dlp: {_on_off(bool(cfg.get('auto_update_ytdlp', True)))}", "set:toggle:auto_update_ytdlp")],
            [(f"🔔 Уведомления: {_on_off(bool(cfg.get('telegram_enabled', False)))}", "set:toggle:telegram_enabled")],
            [("🔑 Обновить токен Яндекса", "act:yandex_login")],
            [("◀️ Главное меню", "menu:home")],
        ])
        return text, kb

    def render_time_picker(self) -> tuple[str, dict]:
        cfg = self._cfg()
        cur = int(cfg.get("schedule_hour", 18))
        btns = [(f"{'• ' if h == cur else ''}{h:02d}:00", f"set:hour:{h}") for h in TIME_HOURS]
        rows = [btns[:4], btns[4:], [("◀️ Назад в настройки", "menu:settings")]]
        return "<b>⏰ Выбери час ежедневной проверки</b>", _kb(rows)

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

    def render_links(self) -> tuple[str, dict]:
        stuck = self._stuck_tracks()
        rows: list[list[tuple[str, str]]] = []
        for tid, item in stuck[:8]:
            label = _shorten(f"{item.get('artist') or ''} – {item.get('title') or tid}", 34)
            rows.append([(f"🎵 {label}", f"linkpick:{tid}")])
        rows.append([("◀️ Главное меню", "menu:home")])
        text = (
            "<b>🔗 Восстановить трек вручную</b>\n\n"
            "Если программа сама не нашла редкий трек или отсеяла его из-за низкого качества, "
            "можешь передать источник вручную двумя способами:\n"
            "1. Скинуть ссылку с YouTube, SoundCloud или Bandcamp.\n"
            "2. Просто переслать сюда готовый MP3/FLAC файл из любого канала или со своего телефона.\n\n"
            "Vault сам подставит оригинальное название, исполнителя и обложку из Яндекса и добавит трек в твои плейлисты.\n\n"
            "Выбери трек из списка ниже либо отправь сообщение вида <code>153192906 https://...</code> "
            "(допиши <code>force</code>, чтобы пропустить проверку качества), либо перешли аудиофайл с ID трека в подписи."
        )
        return text, _kb(rows)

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
            "Сверяет твою медиатеку в Яндекс Музыке и запускает восстановление новых пропавших треков.\n\n"
            "<b>🔗 Восстановить вручную</b>\n"
            "Если редкий трек не нашелся автоматически или отсеялся по качеству, выбери его и отправь ссылку "
            "(YouTube, SoundCloud, Bandcamp) либо просто перешли сюда готовый MP3/FLAC файл. "
            "Vault сам соберет теги и обложку из Яндекса и добавит трек в плейлисты.\n\n"
            "<b>📂 Ранее пропавшие</b>\n"
            "Список треков, которые пропали еще до установки программы. Любой из них можно восстановить по нажатию.\n\n"
            "<b>📜 История</b>\n"
            "Последние восстановления и замены загруженных копий обратно на официальные оригиналы Яндекса.\n\n"
            "<b>⚙️ Настройки</b>\n"
            "Автовосстановление, время проверки (сразу синхронизируется с расписанием ОС), часовой пояс, cookies YouTube и обновление токена Яндекса прямо с телефона."
        )
        return text, _kb([[("◀️ Главное меню", "menu:home")]])

    def _clear_awaiting(self) -> None:
        st = self._tg_state()
        if st.pop("awaiting_link_track_id", None) is not None:
            self._save_tg_state(st)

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
        self.api.send_message(self.chat_id, msg, kb)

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
                self.api.send_message(
                    self.chat_id,
                    f"✅ Вход выполнен ({html.escape(login_name)}). Токен Яндекс Музыки обновлен.",
                    _kb([[("🔄 Проверить сейчас", "act:update"), ("◀️ Главное меню", "menu:home")]]),
                )
            except Exception as exc:
                self.api.send_message(
                    self.chat_id,
                    f"Вход не завершен: {html.escape(str(exc))}",
                    _kb([[("🔑 Повторить вход", "act:yandex_login"), ("◀️ Главное меню", "menu:home")]]),
                )
            finally:
                with self._login_lock:
                    self._login_active = False

        threading.Thread(target=_wait_worker, daemon=True, name="tg-yandex-login").start()

    def handle_callback(self, cb: dict) -> None:
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or "")
        if chat_id != self.chat_id:
            return
        cb_id = str(cb.get("id") or "")
        msg_id = msg.get("message_id")
        data = str(cb.get("data") or "")

        def show(text: str, kb: dict, toast: str = "") -> None:
            if cb_id:
                self.api.answer_callback(cb_id, toast)
            if msg_id is not None:
                if not self.api.edit_message(self.chat_id, int(msg_id), text, kb):
                    self.api.send_message(self.chat_id, text, kb)
            else:
                self.api.send_message(self.chat_id, text, kb)

        if data == "menu:home":
            self._clear_awaiting()
            show(*self.render_home())
        elif data == "menu:queue" or data == "menu:status":
            self._clear_awaiting()
            show(*self.render_queue())
        elif data == "menu:history":
            self._clear_awaiting()
            show(*self.render_history())
        elif data == "menu:settings":
            self._clear_awaiting()
            show(*self.render_settings())
        elif data == "menu:time":
            show(*self.render_time_picker())
        elif data == "menu:tz":
            show(*self.render_tz_picker())
        elif data == "menu:links":
            self._clear_awaiting()
            show(*self.render_links())
        elif data == "menu:help":
            self._clear_awaiting()
            show(*self.render_help())
        elif data.startswith("track:"):
            tid = base_id(data.split(":", 1)[1])
            show(*self.render_track_card(tid))
        elif data == "gray_all_confirm":
            from .pipeline import list_existing_unavailable
            items = list_existing_unavailable(self._catalog_state(), ledger=self._ledger())
            if not items:
                show("Ранее пропавших треков для восстановления не осталось.", _kb([[("◀️ Главное меню", "menu:home")]]))
            else:
                text = (
                    f"<b>Восстановить все ранее пропавшие треки ({len(items)})?</b>\n\n"
                    "Программа проверит каждый трек, найдет лучший вариант, соберет теги с обложкой и добавит в плейлисты. "
                    "Это займет пару минут, итог пришлю отдельным сообщением."
                )
                show(text, _kb([
                    [("✅ Да, запустить", "act:restore_gray_all")],
                    [("◀️ Отмена", "gray:0")],
                ]))
        elif data == "act:restore_gray_all":
            with self._bulk_lock:
                if self._bulk_active:
                    if cb_id:
                        self.api.answer_callback(cb_id, "Восстановление уже идет")
                    return
                self._bulk_active = True
            from .pipeline import list_existing_unavailable
            count = len(list_existing_unavailable(self._catalog_state(), ledger=self._ledger()))
            if cb_id:
                self.api.answer_callback(cb_id, "Запускаю массовое восстановление...")
            show(
                f"▶️ Запустил восстановление всех ранее пропавших треков ({count}).\n"
                "Можешь закрыть чат, итог пришлю по завершении.",
                _kb([[("◀️ Главное меню", "menu:home")]]),
            )

            def _bulk_worker():
                try:
                    try:
                        _, summary = self.restore_runner(None, include_existing=True)
                    except TypeError:
                        _, summary = self.restore_runner(None)
                    stuck = self._stuck_tracks()
                    kb_rows: list[list[tuple[str, str]]] = []
                    if stuck:
                        kb_rows.append([(f"📋 Требуют внимания ({len(stuck)})", "menu:queue")])
                    kb_rows.append([("📜 История", "menu:history"), ("◀️ Главное меню", "menu:home")])
                    self.api.send_message(self.chat_id, html.escape(summary), _kb(kb_rows))
                except Exception as exc:
                    self.api.send_message(
                        self.chat_id,
                        f"Ошибка массового восстановления: {html.escape(str(exc))}",
                        _kb([[("◀️ Главное меню", "menu:home")]]),
                    )
                finally:
                    with self._bulk_lock:
                        self._bulk_active = False

            threading.Thread(target=_bulk_worker, daemon=True, name="tg-restore-all-gray").start()
        elif data.startswith("gray:"):
            page = int(data.split(":", 1)[1]) if data.split(":", 1)[1].isdigit() else 0
            show(*self.render_gray_list(page))
        elif data.startswith("graypick:"):
            tid = base_id(data.split(":", 1)[1])
            track = (self._catalog_state().get("tracks") or {}).get(tid) or {}
            meta = track.get("metadata") or {}
            label = f"{', '.join(meta.get('artists') or [])} – {meta.get('title') or tid}".strip(" –")
            text = f"<b>Восстановить трек?</b>\n{html.escape(label)}\nID: <code>{html.escape(tid)}</code>"
            kb = _kb([
                [("▶️ Восстановить сейчас", f"act:restore_one:{tid}")],
                [("🔗 Ссылка или аудиофайл", f"linkpick:{tid}")],
                [("🙈 Скрыть из списка", f"ignore:{tid}"), ("◀️ К списку", "gray:0")],
            ])
            show(text, kb)
        elif data.startswith("linkpick:"):
            tid = base_id(data.split(":", 1)[1])
            st = self._tg_state()
            st["awaiting_link_track_id"] = tid
            self._save_tg_state(st)
            text = (
                f"Отправь ссылку (YouTube, SoundCloud, Bandcamp) или перешли аудиофайл (MP3/FLAC) "
                f"для трека ID <code>{html.escape(tid)}</code>.\n"
                "Если нужно пропустить проверку качества ссылки, допиши <code>force</code> после адреса."
            )
            show(text, _kb([[("❌ Отмена", "menu:home")]]), "Жду ссылку или аудиофайл")
        elif data.startswith("ignore:"):
            tid = base_id(data.split(":", 1)[1])
            ledger = self._ledger()
            if not ledger.get("account_uid"):
                ledger["account_uid"] = str(self._catalog_state().get("account_uid") or "")
                ledger.setdefault("schema", 1)
                ledger.setdefault("test_runs", {})
            tracks = ledger.setdefault("tracks", {})
            entry = tracks.get(tid)
            if entry is None:
                cat_meta = ((self._catalog_state().get("tracks") or {}).get(tid) or {}).get("metadata") or {}
                entry = {
                    "source_track_id": tid,
                    "title": cat_meta.get("title") or tid,
                    "artist": ", ".join(cat_meta.get("artists") or []),
                }
                tracks[tid] = entry
            entry["status"] = "ignored"
            entry["ignored_at"] = now()
            preview = entry.get("preview_file")
            if preview:
                Path(preview).unlink(missing_ok=True)
                entry["preview_file"] = ""
            self._save_ledger(ledger)
            show(
                f"Трек ID <code>{html.escape(tid)}</code> скрыт и больше не будет предлагаться.",
                _kb([[("↩️ Вернуть", f"unignore:{tid}"), ("◀️ Главное меню", "menu:home")]]),
                "Трек скрыт",
            )
        elif data.startswith("unignore:"):
            tid = base_id(data.split(":", 1)[1])
            ledger = self._ledger()
            entry = (ledger.get("tracks") or {}).get(tid)
            if entry is not None and entry.get("status") == "ignored":
                entry["status"] = "pending"
                entry.pop("ignored_at", None)
                entry.pop("next_retry_at", None)
                self._save_ledger(ledger)
            show(*self.render_track_card(tid), toast="Возвращен в очередь")
        elif data.startswith("send_preview:"):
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
        elif data.startswith("approve_preview:"):
            tid = base_id(data.split(":", 1)[1])
            item = (self._ledger().get("tracks") or {}).get(tid) or {}
            preview = item.get("preview_file")
            if not preview or not Path(preview).is_file():
                if cb_id:
                    self.api.answer_callback(cb_id, "Файл предпрослушки уже удален")
                return
            if cb_id:
                self.api.answer_callback(cb_id, "Загружаю выбранный вариант...")
            save_manual_file(tid, Path(preview), skip_quality_check=True, library_dir=self.library_dir)
            self.api.send_message(self.chat_id, f"▶️ Загружаю выбранный вариант для трека ID <code>{html.escape(tid)}</code>...")
            _, summary = self.restore_runner(tid)
            self.api.send_message(self.chat_id, html.escape(summary), _kb([[("◀️ Главное меню", "menu:home")]]))
        elif data == "act:yandex_login":
            if cb_id:
                self.api.answer_callback(cb_id, "Запрашиваю код входа...")
            self._start_yandex_login_flow()
        elif data.startswith("set:toggle:"):
            key = data.split(":", 2)[2]
            allowed = {
                "auto_restore_real_playlists",
                "upgrade_ugc_to_yandex_catalog",
                "cleanup_after_restore",
                "auto_update_ytdlp",
                "telegram_enabled",
            }
            if key in allowed:
                cur = bool(self._cfg().get(key, False))
                self._save_cfg({key: not cur})
                show(*self.render_settings(), toast=f"Сохранено: {_on_off(not cur)}")
        elif data == "set:cycle:retry":
            cur = int(self._cfg().get("retry_not_found_days", 3))
            nxt = RETRY_CYCLE[(RETRY_CYCLE.index(cur) + 1) % len(RETRY_CYCLE)] if cur in RETRY_CYCLE else 3
            self._save_cfg({"retry_not_found_days": nxt})
            show(*self.render_settings(), toast=f"Пауза повтора: {nxt} дн.")
        elif data == "set:cycle:cookies":
            cur = str(self._cfg().get("youtube_cookies_browser") or "").strip().lower()
            nxt = COOKIES_CYCLE[(COOKIES_CYCLE.index(cur) + 1) % len(COOKIES_CYCLE)] if cur in COOKIES_CYCLE else ""
            self._save_cfg({"youtube_cookies_browser": nxt})
            show(*self.render_settings(), toast=f"YouTube cookies: {nxt or 'выкл'}")
        elif data.startswith("set:hour:"):
            raw_h = data.split(":", 2)[2]
            if raw_h.isdigit():
                h = max(0, min(23, int(raw_h)))
                self._save_cfg({"schedule_hour": h, "schedule_minute": 0})
                synced = False
                try:
                    synced = bool(self.scheduler_sync_fn())
                except Exception:
                    synced = False
                note = " (расписание ОС обновлено)" if synced else ""
                show(*self.render_settings(), toast=f"Время проверки: {h:02d}:00{note}")
        elif data.startswith("set:tz:"):
            raw_idx = data.split(":", 2)[2]
            if raw_idx.isdigit() and 0 <= int(raw_idx) < len(TIMEZONE_CHOICES):
                code, label = TIMEZONE_CHOICES[int(raw_idx)]
                self._save_cfg({"timezone": code})
                synced = False
                try:
                    synced = bool(self.scheduler_sync_fn())
                except Exception:
                    synced = False
                note = " (расписание ОС обновлено)" if synced else ""
                show(*self.render_settings(), toast=f"Пояс: {label}{note}")
        elif data == "act:update":
            if cb_id:
                self.api.answer_callback(cb_id, "Запускаю проверку...")
            self.api.send_message(self.chat_id, "🔄 Проверяю медиатеку и пропавшие треки...")
            _, summary = self.update_runner()
            body, kb = self.render_home()
            self.api.send_message(self.chat_id, f"{html.escape(summary)}\n\n{body}", kb)
        elif data == "act:restore":
            if cb_id:
                self.api.answer_callback(cb_id, "Повторяю очередь...")
            self.api.send_message(self.chat_id, "🔁 Запускаю восстановление очереди...")
            _, summary = self.restore_runner(None)
            self.api.send_message(
                self.chat_id,
                html.escape(summary),
                _kb([[("📋 Требуют внимания", "menu:queue"), ("◀️ Главное меню", "menu:home")]]),
            )
        elif data.startswith("act:restore_one:"):
            tid = base_id(data.split(":", 2)[2])
            if cb_id:
                self.api.answer_callback(cb_id, f"Восстанавливаю {tid}...")
            self.api.send_message(self.chat_id, f"▶️ Восстанавливаю трек ID <code>{html.escape(tid)}</code>...")
            _, summary = self.restore_runner(tid)
            self.api.send_message(
                self.chat_id,
                html.escape(summary),
                _kb([[("◀️ Главное меню", "menu:home")]]),
            )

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

    def handle_message(self, message: dict) -> None:
        chat_id = str((message.get("chat") or {}).get("id") or "")
        if chat_id != self.chat_id:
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
            tid = _extract_track_id_from_text(caption, default_track_id=awaiting_tid, reply_text=reply_text)
            if not tid:
                self.api.send_message(
                    self.chat_id,
                    "Не понятно, к какому треку привязать этот аудиофайл. "
                    "Сначала выбери трек в «Восстановить вручную», либо перешли файл с ID трека в подписи.",
                    _kb([[("🔗 Восстановить вручную", "menu:links"), ("◀️ Главное меню", "menu:home")]]),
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
                    [("▶️ Загрузить в плейлисты сейчас", f"act:restore_one:{tid}")],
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
            self.api.send_message(self.chat_id, "🔄 Проверяю медиатеку и пропавшие треки...")
            _, summary = self.update_runner()
            body, kb = self.render_home()
            self.api.send_message(self.chat_id, f"{html.escape(summary)}\n\n{body}", kb)
            return

        st = self._tg_state()
        awaiting_tid = str(st.get("awaiting_link_track_id") or "")
        reply_msg = message.get("reply_to_message") or {}
        reply_text = str(reply_msg.get("text") or reply_msg.get("caption") or "")
        parsed = _parse_manual_link_text(text, default_track_id=awaiting_tid, reply_text=reply_text)
        if parsed:
            tid, url, skip_q = parsed
            save_manual_source(tid, url, skip_quality_check=skip_q, library_dir=self.library_dir)
            self._clear_awaiting()
            note = " (без проверки качества)" if skip_q else ""
            self.api.send_message(
                self.chat_id,
                f"✅ Ссылка сохранена для трека ID <code>{html.escape(tid)}</code>{note}.",
                _kb([
                    [("▶️ Восстановить трек сейчас", f"act:restore_one:{tid}")],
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
            st = self._tg_state()
            st["last_update_id"] = last_id
            self._save_tg_state(st)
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
            st = _read_json(tg_state_path)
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
    from .telegram_notify import load_credentials

    cfg = load_restore_config(config_path)
    creds = load_credentials(creds_path, cfg)
    if not creds:
        print("Сначала настрой Telegram-бота: python3 -m ymexport telegram --setup")
        return 1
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
            print("Интерактивный Telegram-бот запущен (Ctrl+C для выхода).")
            backoff = 2
            while True:
                try:
                    st = _read_json(tg_state_path)
                    offset = int(st["last_update_id"]) + 1 if st.get("last_update_id") else None
                    updates = api.get_updates(offset=offset, timeout=25)
                    if updates:
                        backoff = 2
                        ctrl.process_updates(updates)
                    else:
                        time.sleep(0.5)
                except KeyboardInterrupt:
                    print("\nTelegram-бот остановлен.")
                    return 0
                except Exception as exc:
                    print(f"Ошибка цикла бота (повтор через {backoff} с): {exc}", flush=True)
                    time.sleep(backoff)
                    backoff = min(30, backoff * 2)
    except BlockingIOError:
        print("Telegram-бот уже запущен в другом процессе.")
        return 0
