"""Concise, zero-spam Telegram notifier for Yandex Music restoration."""
from __future__ import annotations

import argparse
import html
import inspect
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .archive import now
from .logging_utils import configure_logging
from .paths import (
    MISSING_REPORT_NAME,
    MONITORING_DIR,
    RESTORE_QUEUE_DIR,
    TELEGRAM_CREDS_FILE,
    TELEGRAM_STATE_FILE,
)
from .storage import read_json, update_json_locked
from .transport import dump_json, private_write

logger = logging.getLogger("ymexport.telegram_notify")
CREDS_FILE = TELEGRAM_CREDS_FILE
STATE_FILE = TELEGRAM_STATE_FILE
NOTIFY_LEVELS = ("all", "important", "off")
NOTIFY_LEVEL_LABELS = {
    "all": "Всё",
    "important": "Только важное",
    "off": "Выкл",
}


def effective_notify_level(config: dict | None) -> str:
    """Resolve effective notification level: 'all', 'important', or 'off' (back-compat with telegram_enabled)."""
    cfg = config or {}
    raw = str(cfg.get("telegram_notify_level") or "").strip().lower()
    if raw in ("important", "off"):
        return raw
    if not cfg.get("telegram_enabled", False):
        return "off"
    return "all"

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
    data = read_json(creds_path)
    if not data:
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
    data = read_json(path)
    if data:
        data.setdefault("tracks", {})
        return data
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


def build_delta_message(ledger: dict, prev_state: dict, *, only_stuck: bool = False) -> tuple[str | None, dict]:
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

        if not only_stuck and cur["upgraded_from_ugc_id"] and cur["upgraded_from_ugc_id"] != prev.get("upgraded_from_ugc_id"):
            upgraded_lines.append(f"• {label}")
        elif not only_stuck and cur["status"] == "restored" and prev.get("status") != "restored":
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
    from .telegram_bot import TelegramApi
    return TelegramApi(bot_token).send_message(chat_id, html_text, reply_markup)


def _invoke_sender(sender, bot_token: str, chat_id: str, text: str, reply_markup: dict | None = None) -> bool:
    """Call sender cleanly, passing reply_markup only if the callable accepts a 4th argument."""
    if reply_markup is not None:
        try:
            params = list(inspect.signature(sender).parameters.values())
            accepts_markup = any(
                p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
                for p in params
            ) or len(params) >= 4
        except (TypeError, ValueError):
            accepts_markup = False
        if accepts_markup:
            return bool(sender(bot_token, chat_id, text, reply_markup))
    return bool(sender(bot_token, chat_id, text))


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
        tid, item = stuck_items[0]
        if item.get("status") == "missing_cover":
            rows.append([
                {"text": "🖼 Отправить обложку", "callback_data": f"coverpick:{tid}"},
                {"text": "🔁 Повторить", "callback_data": f"act:restore_one:{tid}"},
            ])
        else:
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
    audio_sender=None,
) -> bool:
    from .pipeline import load_restore_config

    cfg = config if config is not None else load_restore_config()
    level = effective_notify_level(cfg)
    if level == "off":
        return False
    creds = load_credentials(creds_path, cfg)
    if not creds:
        return False
    prev_state = _read_state(state_path)
    message, next_state = build_delta_message(ledger, prev_state, only_stuck=(level == "important"))
    if not message:
        if prev_state.get("tracks") != next_state.get("tracks"):
            update_json_locked(state_path, lambda cur: {**cur, "schema": 1, "tracks": next_state["tracks"], "updated_at": now()})
        return False
    stuck_items = _newly_stuck_items(ledger, prev_state)
    markup = _stuck_alert_markup(stuck_items)
    sent = _invoke_sender(sender, creds[0], creds[1], message, markup)
    if sent:
        send_audio_fn = audio_sender
        if send_audio_fn is None and sender is send_telegram_message:
            from .telegram_bot import TelegramApi
            send_audio_fn = TelegramApi(creds[0]).send_audio
        if send_audio_fn is not None:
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
                    try:
                        send_audio_fn(
                            creds[1],
                            Path(preview),
                            caption=caption,
                            title=str(item.get("title") or tid),
                            performer=str(item.get("artist") or ""),
                            reply_markup=preview_kb,
                        )
                    except Exception as exc:
                        logger.warning("Не удалось отправить предпрослушку %s: %s", tid, exc)
        sent_at = now()
        update_json_locked(
            state_path,
            lambda cur: {**cur, "schema": 1, "tracks": next_state["tracks"], "updated_at": sent_at, "last_sent_at": sent_at},
        )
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
    if effective_notify_level(cfg) == "off":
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
    if kind == "token_expired":
        markup = {"inline_keyboard": [[{"text": "🔑 Войти в Яндекс заново", "callback_data": "act:yandex_login"}]]}
    elif kind == "monitor_silence":
        markup = {"inline_keyboard": [[{"text": "🔄 Проверить сейчас", "callback_data": "act:update"}]]}
    sent = _invoke_sender(sender, creds[0], creds[1], text, markup)
    if sent:
        def _record(cur: dict) -> dict:
            alerts = dict(cur.get("critical_alerts") or {})
            alerts[kind] = current.isoformat()
            cur["critical_alerts"] = alerts
            return cur
        update_json_locked(state_path, _record, default={"schema": 1, "tracks": {}})
        return True
    return False


def check_silence_alert(
    *,
    last_run_path: Path = MONITORING_DIR / "last-run.json",
    config: dict | None = None,
    creds_path: Path = CREDS_FILE,
    state_path: Path = STATE_FILE,
    threshold_hours: float = 72.0,
    sender=send_telegram_message,
    current_time: datetime | None = None,
) -> bool:
    """Alert the user if no successful catalog check occurred for >72h (sleep/broken scheduler)."""
    last_run = read_json(last_run_path)
    updated_at = str(last_run.get("updated_at") or "").strip()
    if not updated_at:
        return False
    try:
        last_dt = datetime.fromisoformat(updated_at)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    now_dt = current_time or datetime.now(timezone.utc)
    elapsed_hours = (now_dt - last_dt).total_seconds() / 3600.0
    if elapsed_hours < threshold_hours:
        return False
    days = int(elapsed_hours // 24)
    msg = (
        f"Успешной проверки медиатеки не было уже {int(elapsed_hours)} ч (~{days} дн.). "
        "Возможно, компьютер не просыпался или сбилось фоновое расписание. Нажми «Проверить сейчас» или проверь планировщик."
    )
    return notify_critical_error(
        "monitor_silence",
        msg,
        config=config,
        creds_path=creds_path,
        state_path=state_path,
        sender=sender,
        cooldown_hours=24,
    )


def seed_state_from_ledger(ledger: dict | None, state_path: Path = STATE_FILE) -> None:
    snap = _snapshot_tracks(ledger or {})
    update_json_locked(
        state_path,
        lambda cur: {**cur, "schema": 1, "tracks": snap, "updated_at": now()},
        default={"schema": 1, "tracks": {}},
    )


def detect_chat_info(bot_token: str) -> dict | None:
    """Inspect recent getUpdates and return chat_id + human-readable identity to prevent chat hijacking."""
    url = f"https://api.telegram.org/bot{bot_token.strip()}/getUpdates?limit=20"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read(262144))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    for upd in reversed(data.get("result") or []):
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if chat.get("id") is not None:
            first = str(chat.get("first_name") or "").strip()
            last = str(chat.get("last_name") or "").strip()
            username = str(chat.get("username") or "").strip()
            title = str(chat.get("title") or "").strip()
            full_name = " ".join(p for p in (first, last) if p) or title or "Без имени"
            display = f"{full_name} (@{username})" if username else full_name
            return {
                "chat_id": str(chat["id"]),
                "username": username,
                "first_name": first,
                "last_name": last,
                "title": title,
                "display_name": display,
            }
    return None


def detect_chat_id(bot_token: str) -> str:
    info = detect_chat_info(bot_token)
    return info["chat_id"] if info else ""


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
    configure_logging()

    if args.disable:
        cfg = save_restore_config({**load_restore_config(), "telegram_enabled": False, "telegram_notify_level": "off"})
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
            if manual:
                chat_id = manual
            else:
                info = detect_chat_info(token)
                if info:
                    print(f"Найден чат: {info['display_name']} (chat_id={info['chat_id']})")
                    confirm = input("Это твой чат? Подтвердить привязку? [Д/н]: ").strip().lower()
                    if confirm in ("", "д", "да", "y", "yes"):
                        chat_id = info["chat_id"]
                    else:
                        chat_id = input("Введи свой chat_id вручную (или Enter для отмены): ").strip()
        if not chat_id:
            print("Не удалось определить или подтвердить chat_id. Убедись, что нажал Start в чате с ботом, и повтори.")
            return 1

    save_credentials(token, chat_id, CREDS_FILE)
    save_restore_config({
        **load_restore_config(),
        "telegram_enabled": True,
        "telegram_notify_level": "all",
        "telegram_chat_id": chat_id,
    })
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
