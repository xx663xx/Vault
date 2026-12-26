"""Interactive inline-keyboard Telegram bot and manual-link intake for Vault."""
from __future__ import annotations

import html
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from .archive import now
from .exporter import base_id
from .paths import (
    CONFIG_FILE,
    MANUAL_FILES_DIR,
    RESTORE_QUEUE_DIR,
    STATE_FILE,
    TELEGRAM_CREDS_FILE,
    TELEGRAM_STATE_FILE,
    TOKEN_FILE,
    configured_timezone,
)
from .transport import dump_json

URL_RE = re.compile(r"https?://\S+", re.I)
TRACK_ID_MSG_RE = re.compile(r"(?:^|\bID\s*[:#]?\s*)(\d{3,})", re.I)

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


class TelegramApi:
    """Minimal stdlib Telegram Bot API client supporting inline keyboards and long polling."""

    def __init__(self, bot_token: str):
        self.bot_token = bot_token.strip()

    def call(self, method: str, payload: dict | None = None, *, timeout: int = 20) -> dict | None:
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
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
                {"command": "menu", "description": "Главное меню и кнопки управления"},
                {"command": "settings", "description": "Настройки Vault"},
                {"command": "status", "description": "Статус каталога и очереди"},
                {"command": "update", "description": "Обновить каталог и восстановить треки"},
                {"command": "gray", "description": "Ранее пропавшие треки"},
                {"command": "help", "description": "Краткая справка"},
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


def _kb(rows: list[list[tuple[str, str]]]) -> dict:
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": data} for label, data in row]
            for row in rows if row
        ]
    }


def _on_off(flag: bool) -> str:
    return "ВКЛ" if flag else "ВЫКЛ"


def _shorten(text: str, limit: int = 38) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


class TelegramBotController:
    """Stateless-friendly handler for inline buttons, settings, status, and manual link intake."""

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
        update_runner=None,
        restore_runner=None,
    ):
        self.api = api
        self.chat_id = str(chat_id)
        self.config_path = Path(config_path)
        self.state_path = Path(state_path)
        self.queue_dir = Path(queue_dir)
        self.library_dir = Path(library_dir)
        self.tg_state_path = Path(tg_state_path)
        self.token_path = Path(token_path)
        self.update_runner = update_runner or self._default_update_runner
        self.restore_runner = restore_runner or self._default_restore_runner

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

    def _catalog_state(self) -> dict:
        return _read_json(self.state_path)

    def _default_update_runner(self) -> tuple[bool, str]:
        from .monitor import main as monitor_main
        rc = monitor_main([])
        if rc == 0:
            return True, "Каталог обновлен и проверка восстановления завершена."
        if rc == 41:
            return False, "Токен Яндекс Музыки больше не действует. Запусти вход заново: python3 -m ymexport login"
        return False, f"Обновление завершилось с кодом {rc}. Подробности в data/monitoring/scheduled-run.log."

    def _default_restore_runner(self, track_id: str | None = None) -> tuple[bool, str]:
        from .restore import main as restore_main
        argv = ["--apply", "--force-retry"]
        if track_id:
            argv += ["--track-id", str(track_id)]
        try:
            rc = restore_main(argv)
            if rc == 0:
                return True, f"Восстановление{' трека ' + track_id if track_id else ''} завершено."
            return False, f"Восстановление завершилось с кодом {rc}."
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            return (code == 0), ("Готово." if code == 0 else "Не удалось выполнить восстановление. Проверь токен и каталог.")

    def _last_run(self) -> dict:
        return _read_json(self.state_path.parent / "last-run.json")

    def _format_short_dt(self, iso_value: str | None) -> str:
        if not iso_value:
            return "еще не запускалась"
        from datetime import datetime
        try:
            tz, _ = configured_timezone(self.config_path)
            return datetime.fromisoformat(iso_value).astimezone(tz).strftime("%d.%m в %H:%M")
        except (ValueError, TypeError):
            return str(iso_value)[:16]

    def render_home(self) -> tuple[str, dict]:
        cfg = self._cfg()
        token_ok = self.token_path.is_file() and bool(_read_json(self.token_path).get("access_token"))
        sched = f"{int(cfg.get('schedule_hour', 18)):02d}:{int(cfg.get('schedule_minute', 0)):02d}"
        last_run = self._last_run()
        counts = last_run.get("counts") or {}
        present = counts.get("present")
        new_events = int(last_run.get("new_events") or 0)
        stuck_count = len(self._stuck_tracks())

        lines = ["<b>Vault</b>", ""]
        if not token_ok:
            lines.append("⚠️ Нужен вход в Яндекс Музыку (запусти <code>python3 -m ymexport login</code>)")
            lines.append("")
        if last_run.get("updated_at"):
            checked = self._format_short_dt(last_run.get("updated_at"))
            lines.append(f"Последняя проверка: <b>{html.escape(checked)}</b>")
            if isinstance(present, int):
                present_str = f"{present:,}".replace(",", " ")
                lines.append(f"Треков в медиатеке: <b>{present_str}</b>")
            if new_events:
                lines.append(f"Новых изменений за прогон: <b>{new_events}</b>")
        else:
            lines.append("Последняя проверка: <b>еще не запускалась</b>")
        if stuck_count:
            lines.append(f"В очереди на восстановление: <b>{stuck_count}</b>")
        else:
            lines.append("Очередь восстановления: <b>пуста</b>")
        lines.append("")
        lines.append(f"Автовосстановление: <b>{_on_off(bool(cfg.get('auto_restore_real_playlists')))}</b>")
        lines.append(f"Расписание: <b>{html.escape(sched)}</b>")
        kb = _kb([
            [("🔄 Обновить сейчас", "act:update"), ("📊 Статус", "menu:status")],
            [("⚙️ Настройки", "menu:settings"), ("🔗 Загрузить по ссылке", "menu:links")],
            [("📂 Ранее пропавшие", "gray:0"), ("❓ Помощь", "menu:help")],
        ])
        return "\n".join(lines), kb

    def render_settings(self) -> tuple[str, dict]:
        cfg = self._cfg()
        tz_val = str(cfg.get("timezone") or "").strip()
        tz_short = next((label for code, label in TIMEZONE_CHOICES if code == tz_val), tz_val or "Системный")
        sched = f"{int(cfg.get('schedule_hour', 18)):02d}:{int(cfg.get('schedule_minute', 0)):02d}"
        cookies = str(cfg.get("youtube_cookies_browser") or "").strip() or "выкл"
        retry_days = int(cfg.get("retry_not_found_days", 3))
        text = (
            "<b>⚙️ Настройки Vault</b>\n"
            "Все изменения сразу сохраняются в <code>restore-config.json</code>."
        )
        kb = _kb([
            [(f"Автовосстановление: {_on_off(bool(cfg.get('auto_restore_real_playlists')))}", "set:toggle:auto_restore_real_playlists")],
            [(f"⏰ Время: {sched}", "menu:time"), (f"🌍 Пояс: {tz_short}", "menu:tz")],
            [(f"🔁 Замена на оригинал: {_on_off(bool(cfg.get('upgrade_ugc_to_yandex_catalog', True)))}", "set:toggle:upgrade_ugc_to_yandex_catalog")],
            [(f"⏳ Повтор поиска: {retry_days} дн.", "set:cycle:retry"), (f"🍪 YouTube: {cookies}", "set:cycle:cookies")],
            [(f"🧹 Очистка MP3: {_on_off(bool(cfg.get('cleanup_after_restore', True)))}", "set:toggle:cleanup_after_restore"),
             (f"📦 yt-dlp: {_on_off(bool(cfg.get('auto_update_ytdlp', True)))}", "set:toggle:auto_update_ytdlp")],
            [(f"🔔 Уведомления: {_on_off(bool(cfg.get('telegram_enabled', False)))}", "set:toggle:telegram_enabled")],
            [("◀️ Главное меню", "menu:home")],
        ])
        return text, kb

    def render_time_picker(self) -> tuple[str, dict]:
        cfg = self._cfg()
        cur = int(cfg.get("schedule_hour", 18))
        btns = [(f"{'• ' if h == cur else ''}{h:02d}:00", f"set:hour:{h}") for h in TIME_HOURS]
        rows = [btns[:4], btns[4:], [("◀️ Назад в настройки", "menu:settings")]]
        return "<b>⏰ Выбери час ежедневного запуска</b>", _kb(rows)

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

    def _stuck_tracks(self) -> list[tuple[str, dict]]:
        tracks = (self._ledger().get("tracks") or {})
        return [
            (str(tid), item)
            for tid, item in tracks.items()
            if item.get("status") not in ("restored", "available_again")
        ]

    def render_status(self) -> tuple[str, dict]:
        last_run = self._last_run()
        counts = last_run.get("counts") or {}
        stuck = self._stuck_tracks()
        lines = ["<b>📊 Статус</b>", ""]
        if last_run.get("updated_at"):
            lines.append(f"Последняя проверка: <b>{html.escape(self._format_short_dt(last_run.get('updated_at')))}</b>")
            if isinstance(counts.get("present"), int):
                lines.append(f"Доступно треков: <b>{counts['present']:,}</b>".replace(",", " "))
            if isinstance(counts.get("unavailable"), int):
                lines.append(f"Недоступно в каталоге: <b>{counts['unavailable']}</b>")
            if int(last_run.get("warnings") or 0):
                lines.append(f"Предупреждений при сверке: <b>{last_run['warnings']}</b>")
        else:
            lines.append("Каталог еще не проверялся.")
        lines.append("")
        if stuck:
            lines.append(f"<b>Ждут восстановления ({len(stuck)}):</b>")
            for tid, item in stuck[:8]:
                name = _shorten(f"{item.get('artist') or ''} – {item.get('title') or tid}", 55)
                err = _shorten(item.get("last_error") or item.get("status") or "", 60)
                lines.append(f"• {html.escape(name)} (ID <code>{html.escape(tid)}</code>)\n  <i>{html.escape(err)}</i>")
            if len(stuck) > 8:
                lines.append(f"…и еще {len(stuck) - 8}")
        else:
            lines.append("В очереди на восстановление треков нет.")
        kb = _kb([
            [("▶️ Повторить очередь", "act:restore"), ("🔗 Загрузить по ссылке", "menu:links")],
            [("◀️ Главное меню", "menu:home")],
        ])
        return "\n".join(lines), kb

    def render_links(self) -> tuple[str, dict]:
        stuck = self._stuck_tracks()
        rows: list[list[tuple[str, str]]] = []
        for tid, item in stuck[:8]:
            label = _shorten(f"{item.get('artist') or ''} – {item.get('title') or tid}", 34)
            rows.append([(f"🔗 {label}", f"linkpick:{tid}")])
        rows.append([("◀️ Главное меню", "menu:home")])
        text = (
            "<b>🔗 Загрузить трек по своей ссылке</b>\n\n"
            "Если программа сама не нашла редкий трек или отсеяла копию из-за плохого качества звука, "
            "можешь скинуть свою ссылку на него (YouTube, SoundCloud или Bandcamp). "
            "Vault сам скачает аудио, приклеит оригинальные название и обложку из Яндекса и вернет трек в твои плейлисты.\n\n"
            "Выбери трек из списка ниже либо отправь сообщение вида:\n"
            "<code>153192906 https://soundcloud.com/...</code>\n"
            "Если хочешь загрузить трек без проверки качества, допиши в конце <code>force</code>."
        )
        return text, _kb(rows)

    def render_gray_list(self, page: int = 0) -> tuple[str, dict]:
        from .pipeline import list_existing_unavailable
        state = self._catalog_state()
        if not state:
            return "Каталог еще не собран. Сначала нажми «Обновить сейчас».", _kb([[("◀️ Главное меню", "menu:home")]])
        items = list_existing_unavailable(state)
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
        rows.append([("◀️ Главное меню", "menu:home")])
        text = (
            f"<b>📂 Ранее пропавшие треки ({len(items)})</b> · стр. {page + 1}/{total_pages}\n"
            "Это треки, которые уже были недоступны в твоей медиатеке до установки Vault. "
            "Нажми на любой, чтобы попробовать восстановить его."
        )
        return text, _kb(rows)

    def render_help(self) -> tuple[str, dict]:
        text = (
            "<b>❓ Справка</b>\n\n"
            "<b>🔄 Обновить сейчас</b>\n"
            "Проверяет твою медиатеку в Яндекс Музыке и запускает восстановление новых пропавших треков.\n\n"
            "<b>⚙️ Настройки</b>\n"
            "Включение автовосстановления, время ежедневного запуска, часовой пояс и браузер для cookies YouTube.\n\n"
            "<b>🔗 Загрузить по ссылке</b>\n"
            "Ручная помощь для редких треков. Если программа сама не нашла трек или забраковала его по качеству, "
            "отправь ссылку с YouTube, SoundCloud или Bandcamp (ответом на уведомление бота или в формате <code>ID ссылка</code>). "
            "Vault скачает запись, подставит обложку и теги из Яндекса и загрузит трек в твои плейлисты.\n\n"
            "<b>📂 Ранее пропавшие</b>\n"
            "Показывает треки, которые стали недоступны еще до установки программы, и позволяет точечно восстановить любой из них.\n\n"
            "Если понадобится заново войти в Яндекс Музыку, открой на компьютере <code>Vault.command</code> или <code>Vault.cmd</code> "
            "(либо выполни <code>python3 -m ymexport login</code>)."
        )
        return text, _kb([[("◀️ Главное меню", "menu:home")]])

    def _clear_awaiting(self) -> None:
        st = self._tg_state()
        if st.pop("awaiting_link_track_id", None) is not None:
            self._save_tg_state(st)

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
        elif data == "menu:settings":
            self._clear_awaiting()
            show(*self.render_settings())
        elif data == "menu:time":
            show(*self.render_time_picker())
        elif data == "menu:tz":
            show(*self.render_tz_picker())
        elif data == "menu:status":
            self._clear_awaiting()
            show(*self.render_status())
        elif data == "menu:links":
            self._clear_awaiting()
            show(*self.render_links())
        elif data == "menu:help":
            self._clear_awaiting()
            show(*self.render_help())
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
                [("🔗 Загрузить по своей ссылке", f"linkpick:{tid}")],
                [("◀️ К списку", "gray:0")],
            ])
            show(text, kb)
        elif data.startswith("linkpick:"):
            tid = base_id(data.split(":", 1)[1])
            st = self._tg_state()
            st["awaiting_link_track_id"] = tid
            self._save_tg_state(st)
            text = (
                f"Отправь ссылку (SoundCloud, YouTube, Bandcamp) для трека ID <code>{html.escape(tid)}</code>.\n"
                "Если нужно пропустить проверку качества, допиши <code>force</code> после ссылки."
            )
            show(text, _kb([[("❌ Отмена", "menu:home")]]), "Жду ссылку в чате")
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
                show(*self.render_settings(), toast=f"Время запуска: {h:02d}:00")
        elif data.startswith("set:tz:"):
            raw_idx = data.split(":", 2)[2]
            if raw_idx.isdigit() and 0 <= int(raw_idx) < len(TIMEZONE_CHOICES):
                code, label = TIMEZONE_CHOICES[int(raw_idx)]
                self._save_cfg({"timezone": code})
                show(*self.render_settings(), toast=f"Часовой пояс: {label}")
        elif data == "act:update":
            if cb_id:
                self.api.answer_callback(cb_id, "Запускаю обновление...")
            self.api.send_message(self.chat_id, "🔄 Обновляю каталог и проверяю пропавшие треки...")
            _, summary = self.update_runner()
            self.api.send_message(
                self.chat_id,
                html.escape(summary),
                _kb([[("📊 Статус", "menu:status"), ("◀️ Меню", "menu:home")]]),
            )
        elif data == "act:restore":
            if cb_id:
                self.api.answer_callback(cb_id, "Запускаю восстановление...")
            self.api.send_message(self.chat_id, "▶️ Запускаю восстановление очереди...")
            _, summary = self.restore_runner(None)
            self.api.send_message(
                self.chat_id,
                html.escape(summary),
                _kb([[("📊 Статус", "menu:status"), ("◀️ Меню", "menu:home")]]),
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
                _kb([[("📊 Статус", "menu:status"), ("◀️ Меню", "menu:home")]]),
            )

    def handle_message(self, message: dict) -> None:
        chat_id = str((message.get("chat") or {}).get("id") or "")
        if chat_id != self.chat_id:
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
        if cmd == "/status":
            self._clear_awaiting()
            body, kb = self.render_status()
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
            self.api.send_message(self.chat_id, "🔄 Обновляю каталог и проверяю пропавшие треки...")
            _, summary = self.update_runner()
            self.api.send_message(
                self.chat_id,
                html.escape(summary),
                _kb([[("📊 Статус", "menu:status"), ("◀️ Меню", "menu:home")]]),
            )
            return

        st = self._tg_state()
        awaiting_tid = str(st.get("awaiting_link_track_id") or "")
        reply_text = str((message.get("reply_to_message") or {}).get("text") or "")
        parsed = _parse_manual_link_text(text, default_track_id=awaiting_tid, reply_text=reply_text)
        if parsed:
            tid, url, skip_q = parsed
            save_manual_source(tid, url, skip_quality_check=skip_q, library_dir=self.library_dir)
            self._clear_awaiting()
            note = " (без проверки качества)" if skip_q else ""
            self.api.send_message(
                self.chat_id,
                f"✅ Ссылка сохранена для трека ID <code>{html.escape(tid)}</code>{note}.\n"
                "Пауза повтора сброшена автоматически.",
                _kb([
                    [("▶️ Восстановить этот трек сейчас", f"act:restore_one:{tid}")],
                    [("◀️ Главное меню", "menu:home")],
                ]),
            )
            return

        if awaiting_tid:
            self.api.send_message(
                self.chat_id,
                "Не вижу ссылки в сообщении. Отправь URL вида <code>https://...</code> или нажми Отмена.",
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
            # Persist offset BEFORE running long actions so restarts never replay commands.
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
    """Process any pending Telegram bot button taps or manual-link messages without staying resident."""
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
        # Live bot daemon is already polling Telegram; skip to avoid HTTP 409 getUpdates conflict.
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
            print("Интерактивный Telegram-бот запущен. Управляй настройками прямо кнопками в Telegram (Ctrl+C – выход).")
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
