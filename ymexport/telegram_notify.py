"""Concise, zero-spam Telegram notifier for Yandex Music restoration."""
from __future__ import annotations

import argparse
import html
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .archive import now
from .paths import MISSING_REPORT_NAME, RESTORE_QUEUE_DIR, TELEGRAM_CREDS_FILE, TELEGRAM_STATE_FILE
from .transport import dump_json, private_write

CREDS_FILE = TELEGRAM_CREDS_FILE
STATE_FILE = TELEGRAM_STATE_FILE

QUEUE_ALERT_STATUSES = {
    "source_not_found",
    "low_audio_quality",
    "missing_cover",
    "missing_file",
    "preparation_failed",
    "failed",
    "no_writable_destinations",
}

SHORT_REASONS = {
    "source_not_found": "не найден на SoundCloud/YouTube/Bandcamp",
    "low_audio_quality": "найденные копии не прошли проверку качества",
    "missing_cover": "не нашлась обложка",
    "missing_file": "нет локального файла",
    "preparation_failed": "ошибка сборки MP3",
    "failed": "ошибка загрузки в Яндекс",
    "no_writable_destinations": "нет доступных для записи плейлистов",
}


def load_credentials(creds_path: Path = CREDS_FILE, config: dict | None = None) -> tuple[str, str] | None:
    try:
        data = json.loads(Path(creds_path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    token = str(data.get("bot_token") or "").strip()
    chat_id = str(data.get("chat_id") or (config or {}).get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
        return None
    return token, chat_id


def save_credentials(bot_token: str, chat_id: str, creds_path: Path = CREDS_FILE) -> None:
    payload = json.dumps({"bot_token": bot_token.strip(), "chat_id": str(chat_id).strip()},
                         ensure_ascii=False, indent=2) + "\n"
    private_write(Path(creds_path), payload.encode("utf-8"))


def _read_state(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("tracks", {})
            return data
    except (FileNotFoundError, ValueError, OSError):
        pass
    return {"schema": 1, "tracks": {}}


def _short_reason(item: dict) -> str:
    status = str(item.get("status") or "")
    err = str(item.get("last_error") or "").strip()
    if "авторизацию" in err.lower() or "cookies" in err.lower():
        return "YouTube просит cookies"
    if status == "low_audio_quality":
        q = item.get("audio_quality") or {}
        score = q.get("quality_score")
        if score is not None:
            return f"низкое качество звука ({score}/100)"
    return SHORT_REASONS.get(status, err[:90] or status)


def _format_dests(item: dict) -> str:
    parts = []
    for dest in (item.get("destinations") or {}).values():
        if dest.get("status") != "done":
            continue
        if dest.get("kind") == "likes":
            parts.append("Мне нравится")
        else:
            title = dest.get("title") or dest.get("id")
            pos = dest.get("applied_position")
            parts.append(f"{title} #{pos}" if pos else str(title))
    return ", ".join(parts[:3]) + (f" +{len(parts) - 3}" if len(parts) > 3 else "")


def _track_label(item: dict) -> str:
    artist = str(item.get("artist") or "").strip()
    title = str(item.get("title") or item.get("source_track_id") or "").strip()
    return f"{artist} – {title}" if artist else title


def _snapshot_tracks(ledger: dict) -> dict[str, dict]:
    snap = {}
    for tid, item in (ledger.get("tracks") or {}).items():
        snap[str(tid)] = {
            "status": str(item.get("status") or ""),
            "strategy": str(item.get("strategy") or ""),
            "upgraded_from_ugc_id": str(item.get("upgraded_from_ugc_id") or ""),
            "reason": _short_reason(item) if item.get("status") in QUEUE_ALERT_STATUSES else "",
        }
    return snap


def build_delta_message(ledger: dict, prev_state: dict) -> tuple[str | None, dict]:
    """Return (html_message_or_None, next_state). Silent when nothing changed."""
    prev_tracks = prev_state.get("tracks") or {}
    next_tracks = _snapshot_tracks(ledger)
    restored_lines: list[str] = []
    upgraded_lines: list[str] = []
    stuck_lines: list[str] = []

    for tid, item in (ledger.get("tracks") or {}).items():
        tid = str(tid)
        prev = prev_tracks.get(tid) or {}
        cur = next_tracks[tid]
        label = html.escape(_track_label(item))

        if cur["upgraded_from_ugc_id"] and cur["upgraded_from_ugc_id"] != prev.get("upgraded_from_ugc_id"):
            upgraded_lines.append(f"• {label}")
        elif cur["status"] == "restored" and prev.get("status") != "restored":
            dests = _format_dests(item)
            suffix = f" ({html.escape(dests)})" if dests else ""
            restored_lines.append(f"• {label}{suffix}")
        elif cur["status"] in QUEUE_ALERT_STATUSES:
            if prev.get("status") != cur["status"] or prev.get("reason") != cur["reason"]:
                reason = html.escape(cur["reason"])
                stuck_lines.append(f"• {label} (ID <code>{html.escape(tid)}</code>)\n  <i>{reason}</i>")

    next_state = {**prev_state, "schema": 1, "tracks": next_tracks, "updated_at": now()}
    if not (restored_lines or upgraded_lines or stuck_lines):
        return None, next_state

    sections: list[str] = []
    for heading, lines in (
        ("Восстановлено", restored_lines),
        ("Заменено на оригинал Яндекса", upgraded_lines),
        ("Не удалось восстановить", stuck_lines),
    ):
        if not lines:
            continue
        shown = lines[:8]
        if len(lines) > 8:
            shown.append(f"…и еще {len(lines) - 8} (подробнее в reports/{MISSING_REPORT_NAME})")
        sections.append(f"<b>{heading} ({len(lines)})</b>\n" + "\n".join(shown))

    return "\n\n".join(sections), next_state


def send_telegram_message(bot_token: str, chat_id: str, html_text: str, reply_markup: dict | None = None) -> bool:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    if reply_markup is not None:
        body = json.dumps({
            "chat_id": str(chat_id),
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": reply_markup,
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST",
        )
    else:
        payload = urllib.parse.urlencode({
            "chat_id": chat_id,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }).encode("utf-8")
        req = urllib.request.Request(url, data=payload, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read(65536))
            return bool(isinstance(data, dict) and data.get("ok"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def _newly_stuck_items(ledger: dict, prev_state: dict) -> list[tuple[str, dict]]:
    prev_tracks = prev_state.get("tracks") or {}
    next_tracks = _snapshot_tracks(ledger)
    result = []
    for tid, item in (ledger.get("tracks") or {}).items():
        tid = str(tid)
        cur = next_tracks[tid]
        prev = prev_tracks.get(tid) or {}
        if cur["status"] in QUEUE_ALERT_STATUSES:
            if prev.get("status") != cur["status"] or prev.get("reason") != cur["reason"]:
                result.append((tid, item))
    return result


def _stuck_alert_markup(stuck_items: list[tuple[str, dict]]) -> dict | None:
    if not stuck_items:
        return None
    rows = []
    if len(stuck_items) == 1:
        tid, _ = stuck_items[0]
        rows.append([
            {"text": "🔗 Ссылка или файл", "callback_data": f"linkpick:{tid}"},
            {"text": "🔁 Повторить", "callback_data": f"act:restore_one:{tid}"},
        ])
        rows.append([
            {"text": "🙈 Не восстанавливать", "callback_data": f"ignore:{tid}"},
        ])
    else:
        for tid, item in stuck_items[:3]:
            label = _track_label(item)[:26]
            rows.append([
                {"text": f"🔗 {label}", "callback_data": f"linkpick:{tid}"},
                {"text": "🙈 Пропустить", "callback_data": f"ignore:{tid}"},
            ])
        rows.append([{"text": "📋 Открыть список", "callback_data": "menu:queue"}])
    return {"inline_keyboard": rows}


def notify_restore_changes(
    ledger: dict,
    *,
    config: dict | None = None,
    creds_path: Path = CREDS_FILE,
    state_path: Path = STATE_FILE,
    sender=send_telegram_message,
) -> bool:
    from .pipeline import load_restore_config

    cfg = config if config is not None else load_restore_config()
    if not cfg.get("telegram_enabled", False):
        return False
    creds = load_credentials(creds_path, cfg)
    if not creds:
        return False
    prev_state = _read_state(state_path)
    message, next_state = build_delta_message(ledger, prev_state)
    if not message:
        if prev_state.get("tracks") != next_state.get("tracks"):
            dump_json(state_path, next_state)
        return False
    stuck_items = _newly_stuck_items(ledger, prev_state)
    markup = _stuck_alert_markup(stuck_items) if sender is send_telegram_message else None
    sent = sender(creds[0], creds[1], message, markup) if markup is not None else sender(creds[0], creds[1], message)
    if sent:
        if sender is send_telegram_message:
            from .telegram_bot import TelegramApi
            api = TelegramApi(creds[0])
            for tid, item in stuck_items[:3]:
                preview = item.get("preview_file")
                if item.get("status") == "low_audio_quality" and preview and Path(preview).is_file():
                    q = item.get("audio_quality") or {}
                    score = q.get("quality_score")
                    caption = (
                        f"<b>Предпрослушка:</b> {html.escape(_track_label(item))}\n"
                        f"Оценка качества: {score}/100 (отсеян автоматически)."
                    )
                    preview_kb = {"inline_keyboard": [
                        [{"text": "✅ Загрузить этот вариант", "callback_data": f"approve_preview:{tid}"}],
                        [
                            {"text": "🔗 Своя ссылка или файл", "callback_data": f"linkpick:{tid}"},
                            {"text": "🙈 Не восстанавливать", "callback_data": f"ignore:{tid}"},
                        ],
                    ]}
                    api.send_audio(
                        creds[1],
                        Path(preview),
                        caption=caption,
                        title=str(item.get("title") or tid),
                        performer=str(item.get("artist") or ""),
                        reply_markup=preview_kb,
                    )
        next_state["last_sent_at"] = now()
        dump_json(state_path, next_state)
        return True
    return False


def notify_critical_error(
    kind: str,
    message: str,
    *,
    config: dict | None = None,
    creds_path: Path = CREDS_FILE,
    state_path: Path = STATE_FILE,
    sender=send_telegram_message,
    cooldown_hours: int = 24,
) -> bool:
    from .pipeline import load_restore_config

    cfg = config if config is not None else load_restore_config()
    if not cfg.get("telegram_enabled", False):
        return False
    creds = load_credentials(creds_path, cfg)
    if not creds:
        return False
    state = _read_state(state_path)
    last_iso = (state.get("critical_alerts") or {}).get(kind)
    current = datetime.now(timezone.utc)
    if last_iso:
        try:
            prev_dt = datetime.fromisoformat(last_iso)
            if prev_dt.tzinfo is None:
                prev_dt = prev_dt.replace(tzinfo=timezone.utc)
            if current - prev_dt < timedelta(hours=cooldown_hours):
                return False
        except ValueError:
            pass
    text = f"<b>⚠️ Требуется внимание</b>\n{html.escape(message)}"
    markup = None
    if kind == "token_expired" and sender is send_telegram_message:
        markup = {"inline_keyboard": [[{"text": "🔑 Войти в Яндекс заново", "callback_data": "act:yandex_login"}]]}
    sent = sender(creds[0], creds[1], text, markup) if markup is not None else sender(creds[0], creds[1], text)
    if sent:
        alerts = dict(state.get("critical_alerts") or {})
        alerts[kind] = current.isoformat()
        state["critical_alerts"] = alerts
        dump_json(state_path, state)
        return True
    return False


def seed_state_from_ledger(ledger: dict | None, state_path: Path = STATE_FILE) -> None:
    state = _read_state(state_path)
    state["tracks"] = _snapshot_tracks(ledger or {})
    state["updated_at"] = now()
    dump_json(state_path, state)


def detect_chat_id(bot_token: str) -> str:
    url = f"https://api.telegram.org/bot{bot_token.strip()}/getUpdates?limit=20"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read(262144))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return ""
    for upd in reversed(data.get("result") or []):
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if chat.get("id") is not None:
            return str(chat["id"])
    return ""


def _seed_current_project_ledger(state_path: Path = STATE_FILE) -> None:
    ledger_path = RESTORE_QUEUE_DIR / "restore-state.json"
    if ledger_path.is_file():
        try:
            seed_state_from_ledger(json.loads(ledger_path.read_text(encoding="utf-8")), state_path=state_path)
        except (OSError, ValueError):
            pass


def main(argv=None) -> int:
    from .pipeline import load_restore_config, save_restore_config
    from .platform_utils import safe_umask
    from .telegram_bot import TelegramApi, TelegramBotController, poll_once, run_bot_loop

    parser = argparse.ArgumentParser(description="Telegram-бот и уведомления Vault.")
    parser.add_argument("--setup", action="store_true", help="Подключить бота по токену и открыть меню настроек")
    parser.add_argument("--bot", "--listen", dest="bot", action="store_true",
                        help="Запустить интерактивный режим бота с inline-кнопками")
    parser.add_argument("--quiet", action="store_true",
                        help="Не присылать приветственное меню при старте --bot (для фоновой службы)")
    parser.add_argument("--install-service", action="store_true",
                        help="Запустить Telegram-бота в фоне и добавить в автозапуск ОС")
    parser.add_argument("--uninstall-service", action="store_true",
                        help="Остановить фонового Telegram-бота и убрать из автозапуска ОС")
    parser.add_argument("--poll", action="store_true",
                        help="Разово обработать новые команды, нажатия кнопок и ссылки из Telegram")
    parser.add_argument("--token", help="Токен бота от @BotFather")
    parser.add_argument("--chat-id", help="ID чата в Telegram (если не указан, определяется по /start)")
    parser.add_argument("--test", action="store_true", help="Отправить тестовое сообщение с главным меню")
    parser.add_argument("--disable", action="store_true", help="Отключить Telegram-уведомления")
    args = parser.parse_args(argv)
    safe_umask(0o077)

    if args.disable:
        cfg = save_restore_config({**load_restore_config(), "telegram_enabled": False})
        print("Telegram-уведомления отключены.", json.dumps(cfg, ensure_ascii=False))
        return 0

    if args.install_service:
        from .os_scheduler import install_telegram_bot_service
        ok, msg = install_telegram_bot_service()
        print(msg)
        return 0 if ok else 1

    if args.uninstall_service:
        from .os_scheduler import uninstall_telegram_bot_service
        ok, msg = uninstall_telegram_bot_service()
        print(msg)
        return 0 if ok else 1

    if args.poll:
        count = poll_once()
        print(f"Обработано событий Telegram: {count}.")
        return 0

    if args.bot:
        return run_bot_loop(send_welcome=not args.quiet)

    if args.test:
        cfg = load_restore_config()
        creds = load_credentials(CREDS_FILE, cfg)
        if not creds:
            print("Сначала настрой бота: python3 -m ymexport telegram --setup")
            return 1
        api = TelegramApi(creds[0])
        ctrl = TelegramBotController(api, creds[1])
        body, kb = ctrl.render_home()
        ok = api.send_message(creds[1], body, kb)
        print("Главное меню отправлено в Telegram." if ok else "Не удалось отправить сообщение. Проверь токен, chat_id и сеть.")
        return 0 if ok else 1

    token = (args.token or "").strip()
    chat_id = (args.chat_id or "").strip()
    if args.setup or not (token and chat_id):
        if not token:
            print("1. Открой @BotFather в Telegram, создай бота командой /newbot и скопируй его токен.")
            token = input("Вставь токен бота: ").strip()
        if not token or any(c.isspace() for c in token):
            print("Токен не указан или содержит лишние пробелы.")
            return 1
        if not chat_id:
            print("2. Открой своего бота в Telegram, нажми Start (/start) и затем нажми Enter здесь.")
            manual = input("Нажми Enter для автоопределения (или введи chat_id вручную): ").strip()
            chat_id = manual or detect_chat_id(token)
        if not chat_id:
            print("Не удалось определить chat_id. Убедись, что нажал Start в чате с ботом, и повтори.")
            return 1

    save_credentials(token, chat_id, CREDS_FILE)
    save_restore_config({**load_restore_config(), "telegram_enabled": True, "telegram_chat_id": chat_id})
    _seed_current_project_ledger(STATE_FILE)
    api = TelegramApi(token)
    api.set_commands()
    ctrl = TelegramBotController(api, chat_id)
    body, kb = ctrl.render_home()
    ok = api.send_message(
        chat_id,
        "<b>Telegram-бот подключен</b>\n\n" + body,
        kb,
    )
    if not ok:
        print("Данные сохранены, но приветственное сообщение не отправилось. Проверь токен и доступ к Telegram.")
        return 1
    print(f"Готово! Бот подключен (chat_id={chat_id}), главное меню с кнопками отправлено в Telegram.")
    if args.setup:
        try:
            ans = input("Запустить интерактивный режим бота сейчас, чтобы настроить все кнопками в Telegram? [Д/н]: ").strip().lower()
        except EOFError:
            ans = "n"
        if ans in ("", "д", "да", "y", "yes"):
            return run_bot_loop(send_welcome=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
