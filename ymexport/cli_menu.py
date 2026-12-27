"""Interactive terminal menu for configuring and running Vault without memorizing flags."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from .paths import (
    CATALOG_REPORT,
    CONFIG_FILE,
    MANUAL_FILES_DIR,
    MISSING_REPORT,
    RESTORE_QUEUE_DIR,
    STATE_FILE,
    TELEGRAM_CREDS_FILE,
    TOKEN_FILE,
    configured_timezone,
)
from .pipeline import (
    build_dry_run_summary,
    list_deleted_playlists,
    list_existing_unavailable,
    load_restore_config,
    save_restore_config,
)
from .platform_utils import IS_WINDOWS
from .storage import read_json
from .telegram_bot import COOKIES_CYCLE, RETRY_CYCLE, TIMEZONE_CHOICES, save_manual_source
from .telegram_notify import NOTIFY_LEVEL_LABELS, NOTIFY_LEVELS, effective_notify_level


def _on_off(flag: bool) -> str:
    return "ВКЛ" if flag else "ВЫКЛ"


def _open_file(path: Path) -> None:
    if not path.is_file():
        print(f"Файл еще не создан: {path}")
        return
    if IS_WINDOWS:
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.run(["open", str(path)], check=False)
    else:
        subprocess.run(["xdg-open", str(path)], check=False)


def _settings_menu() -> None:
    while True:
        cfg = load_restore_config(CONFIG_FILE)
        tz_val = str(cfg.get("timezone") or "").strip()
        tz_name = next((label for code, label in TIMEZONE_CHOICES if code == tz_val), tz_val or "Системный")
        sched = f"{int(cfg.get('schedule_hour', 18)):02d}:{int(cfg.get('schedule_minute', 0)):02d}"
        cookies = str(cfg.get("youtube_cookies_browser") or "").strip() or "выкл"
        print("\n--- Настройки Vault ---")
        print(f"1. Автовосстановление в реальные плейлисты: {_on_off(bool(cfg.get('auto_restore_real_playlists')))}")
        print(f"2. Время ежедневного запуска: {sched}")
        print(f"3. Часовой пояс: {tz_name}")
        print(f"4. Автозамена UGC-копии на оригинал Яндекса: {_on_off(bool(cfg.get('upgrade_ugc_to_yandex_catalog', True)))}")
        print(f"5. Пауза перед повтором поиска: {int(cfg.get('retry_not_found_days', 3))} дн.")
        print(f"6. Cookies YouTube из браузера: {cookies}")
        print(f"7. Автоудаление временных MP3: {_on_off(bool(cfg.get('cleanup_after_restore', True)))}")
        print(f"8. Автообновление yt-dlp: {_on_off(bool(cfg.get('auto_update_ytdlp', True)))}")
        level = effective_notify_level(cfg)
        print(f"9. Уведомления Telegram: {NOTIFY_LEVEL_LABELS.get(level, level)}")
        print("0. Назад")
        choice = input("Выбери пункт: ").strip()
        if choice == "0" or not choice:
            return
        if choice == "1":
            cur_auto = bool(cfg.get("auto_restore_real_playlists"))
            if not cur_auto and STATE_FILE.is_file():
                state = read_json(STATE_FILE)
                ledger = read_json(RESTORE_QUEUE_DIR / "restore-state.json")
                plan = build_dry_run_summary(state, MANUAL_FILES_DIR, RESTORE_QUEUE_DIR, ledger=ledger)
                print("\n" + plan["text"] + "\n")
                confirm = input("Включить автовосстановление в реальные плейлисты? [д/Н]: ").strip().lower()
                if confirm not in ("д", "да", "y", "yes"):
                    continue
            save_restore_config({**cfg, "auto_restore_real_playlists": not cur_auto})
        elif choice == "2":
            raw = input("Введи время в формате ЧЧ:ММ (например 18:00): ").strip()
            parts = raw.split(":")
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                h, m = max(0, min(23, int(parts[0]))), max(0, min(59, int(parts[1])))
                save_restore_config({**cfg, "schedule_hour": h, "schedule_minute": m})
                from .os_scheduler import sync_scheduler_if_installed
                synced = sync_scheduler_if_installed()
                print(f"Сохранено: {h:02d}:{m:02d}" + (" (расписание ОС обновлено)." if synced else "."))
            else:
                print("Неверный формат времени.")
        elif choice == "3":
            for idx, (code, label) in enumerate(TIMEZONE_CHOICES):
                print(f"  {idx}. {label}" + (f" ({code})" if code else ""))
            raw = input("Номер пояса или IANA-имя (Enter – отмена): ").strip()
            updated_tz = False
            if raw.isdigit() and 0 <= int(raw) < len(TIMEZONE_CHOICES):
                save_restore_config({**cfg, "timezone": TIMEZONE_CHOICES[int(raw)][0]})
                updated_tz = True
            elif raw:
                save_restore_config({**cfg, "timezone": raw})
                updated_tz = True
            if updated_tz:
                from .os_scheduler import sync_scheduler_if_installed
                if sync_scheduler_if_installed():
                    print("Расписание ОС обновлено под новый часовой пояс.")
        elif choice == "4":
            save_restore_config({**cfg, "upgrade_ugc_to_yandex_catalog": not bool(cfg.get("upgrade_ugc_to_yandex_catalog", True))})
        elif choice == "5":
            cur = int(cfg.get("retry_not_found_days", 3))
            nxt = RETRY_CYCLE[(RETRY_CYCLE.index(cur) + 1) % len(RETRY_CYCLE)] if cur in RETRY_CYCLE else 3
            save_restore_config({**cfg, "retry_not_found_days": nxt})
        elif choice == "6":
            cur = str(cfg.get("youtube_cookies_browser") or "").strip().lower()
            nxt = COOKIES_CYCLE[(COOKIES_CYCLE.index(cur) + 1) % len(COOKIES_CYCLE)] if cur in COOKIES_CYCLE else ""
            save_restore_config({**cfg, "youtube_cookies_browser": nxt})
        elif choice == "7":
            save_restore_config({**cfg, "cleanup_after_restore": not bool(cfg.get("cleanup_after_restore", True))})
        elif choice == "8":
            save_restore_config({**cfg, "auto_update_ytdlp": not bool(cfg.get("auto_update_ytdlp", True))})
        elif choice == "9":
            cur_lvl = effective_notify_level(cfg)
            nxt_lvl = NOTIFY_LEVELS[(NOTIFY_LEVELS.index(cur_lvl) + 1) % len(NOTIFY_LEVELS)] if cur_lvl in NOTIFY_LEVELS else "all"
            save_restore_config({
                **cfg,
                "telegram_notify_level": nxt_lvl,
                "telegram_enabled": nxt_lvl != "off",
            })


def _telegram_menu() -> None:
    from .telegram_notify import main as tg_main

    while True:
        cfg = load_restore_config(CONFIG_FILE)
        has_creds = TELEGRAM_CREDS_FILE.is_file()
        print("\n--- Telegram-бот ---")
        print(f"Статус: {'подключен' if has_creds else 'не настроен'} | Уведомления: {_on_off(bool(cfg.get('telegram_enabled')))}")
        print("1. Подключить бота (вставить токен от @BotFather)")
        print("2. Запустить бота в фоне постоянно (автозапуск ОС, кнопки работают всегда)")
        print("3. Остановить и удалить фонового бота из автозапуска")
        print("4. Запустить бота в этом окне терминала (до Ctrl+C)")
        print("5. Отправить главное меню с кнопками в Telegram (тест)")
        print("6. Разово проверить ответы и команды из Telegram")
        print("0. Назад")
        choice = input("Выбери пункт: ").strip()
        if choice == "0" or not choice:
            return
        if choice == "1":
            tg_main(["--setup"])
        elif choice == "2":
            tg_main(["--install-service"])
        elif choice == "3":
            tg_main(["--uninstall-service"])
        elif choice == "4":
            tg_main(["--bot"])
        elif choice == "5":
            tg_main(["--test"])
        elif choice == "6":
            tg_main(["--poll"])


def _gray_tracks_menu() -> None:
    from .restore import main as restore_main

    if not STATE_FILE.is_file():
        print("Каталог еще не собран. Сначала выполни пункт 1 (Обновить каталог).")
        return
    state = read_json(STATE_FILE)
    items = list_existing_unavailable(state, ledger=read_json(RESTORE_QUEUE_DIR / "restore-state.json"))
    if not items:
        print("Ранее пропавших треков в каталоге не найдено.")
        return
    print(f"\nНайдено ранее пропавших треков: {len(items)}")
    for idx, tr in enumerate(items[:20], 1):
        pls = ", ".join(list(tr["memberships"].values())[:2])
        print(f"  {idx}. [{tr['track_id']}] {tr['artist']} – {tr['title']} ({pls})")
    if len(items) > 20:
        print(f"  …и еще {len(items) - 20} (полный список: python3 -m ymexport restore --list-existing-unavailable)")
    print("\nВведи номер трека или его ID для восстановления, 'all' для всех сразу, либо Enter для возврата.")
    choice = input("Выбор: ").strip()
    if not choice:
        return
    if choice.lower() == "all":
        confirm = input("Восстановить все ранее пропавшие треки в реальные плейлисты? [д/Н]: ").strip().lower()
        if confirm in ("д", "да", "y", "yes"):
            try:
                restore_main(["--apply", "--include-existing-unavailable", "--force-retry"])
            except SystemExit:
                pass
        return
    tid = choice
    if choice.isdigit() and 1 <= int(choice) <= min(20, len(items)):
        tid = items[int(choice) - 1]["track_id"]
    link = input("Опционально вставь ручную ссылку (Enter – автопоиск): ").strip()
    if link.startswith(("http://", "https://")):
        save_manual_source(tid, link, library_dir=MANUAL_FILES_DIR)
        print("Ссылка сохранена в data/manual-files/manual-sources.json.")
    try:
        restore_main(["--apply", "--force-retry", "--track-id", tid])
    except SystemExit:
        pass


def _scheduler_menu() -> None:
    from .os_scheduler import install_scheduler, uninstall_scheduler

    print("\n--- Фоновый автозапуск ---")
    print("1. Установить / обновить ежедневное расписание ОС")
    print("2. Удалить расписание ОС")
    print("0. Назад")
    choice = input("Выбери пункт: ").strip()
    if choice == "1":
        _, msg = install_scheduler()
        print(msg)
    elif choice == "2":
        _, msg = uninstall_scheduler()
        print(msg)


def _deleted_playlists_menu() -> None:
    from .restore import main as restore_main

    if not STATE_FILE.is_file():
        print("Каталог еще не собран.")
        return
    state = read_json(STATE_FILE)
    ledger = read_json(RESTORE_QUEUE_DIR / "restore-state.json")
    deleted = list_deleted_playlists(state, ledger)
    if not deleted:
        print("Удаленных личных плейлистов не обнаружено.")
        return
    print("\n--- Удаленные плейлисты (можно пересоздать из снимка) ---")
    for idx, pl in enumerate(deleted, 1):
        print(f"  {idx}. {pl['title']} ({pl['playlist_id']}) – треков в снимке: {pl['track_count']}")
    choice = input("Введи номер для пересоздания (Enter – назад): ").strip()
    if choice.isdigit() and 1 <= int(choice) <= len(deleted):
        chosen = deleted[int(choice) - 1]
        confirm = input(f"Пересоздать плейлист «{chosen['title']}» в аккаунте? [д/Н]: ").strip().lower()
        if confirm in ("д", "да", "y", "yes"):
            try:
                restore_main(["--restore-playlist", chosen["playlist_id"]])
            except SystemExit:
                pass


def run_interactive_menu() -> int:
    from .doctor import main as doctor_main
    from .monitor import main as monitor_main
    from .restore import main as restore_main

    while True:
        cfg = load_restore_config(CONFIG_FILE)
        token_ok = TOKEN_FILE.is_file() and bool(read_json(TOKEN_FILE).get("access_token"))
        tg_ok = TELEGRAM_CREDS_FILE.is_file()
        sched = f"{int(cfg.get('schedule_hour', 18)):02d}:{int(cfg.get('schedule_minute', 0)):02d}"
        ledger = read_json(RESTORE_QUEUE_DIR / "restore-state.json")
        tracks = (ledger.get("tracks") or {}).values()
        queued = sum(1 for t in tracks if t.get("status") not in ("restored", "available_again", "ignored"))
        last_run = read_json(STATE_FILE.parent / "last-run.json")
        present = (last_run.get("counts") or {}).get("present")
        deleted_pls = list_deleted_playlists(read_json(STATE_FILE), ledger) if STATE_FILE.is_file() else []

        print("\n========================================")
        print("  Vault (Яндекс Музыка)")
        print("========================================")
        print(f"  Токен Яндекса: {'подключен' if token_ok else 'НЕ НАСТРОЕН (выбери пункт 3)'}")
        print(f"  Автовосстановление: {_on_off(bool(cfg.get('auto_restore_real_playlists')))} | Расписание: {sched}")
        med_str = f"Треков: {present} | " if isinstance(present, int) else ""
        print(f"  {med_str}В очереди: {queued} | Telegram-бот: {'подключен' if tg_ok else 'не настроен'}")
        print("----------------------------------------")
        print("  1. Обновить каталог и запустить восстановление")
        print("  2. Настройки")
        print("  3. Войти в Яндекс Музыку (получить / обновить токен)")
        print("  4. Telegram-бот (подключить / запустить меню с кнопками)")
        print("  5. Ранее пропавшие треки (посмотреть / восстановить)")
        print("  6. Фоновый автозапуск (установить / удалить расписание)")
        print("  7. Повторить восстановление очереди сейчас")
        print("  8. Проверить систему (doctor)")
        print("  9. Открыть HTML-отчеты в браузере")
        if deleted_pls:
            print(f" 10. Пересоздать удаленный плейлист из снимка ({len(deleted_pls)})")
        print("  0. Выход")
        try:
            choice = input("\nВыбери действие: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

        if choice == "0":
            return 0
        if choice == "1":
            monitor_main([])
        elif choice == "2":
            _settings_menu()
        elif choice == "3":
            from .__main__ import main as cli_main
            cli_main(["login"])
        elif choice == "4":
            _telegram_menu()
        elif choice == "5":
            _gray_tracks_menu()
        elif choice == "6":
            _scheduler_menu()
        elif choice == "7":
            try:
                argv = ["--auto"]
                restore_main(argv)
            except SystemExit:
                pass
        elif choice == "8":
            doctor_main(["--check-auth"])
        elif choice == "9":
            _open_file(CATALOG_REPORT)
            _open_file(MISSING_REPORT)
        elif choice == "10" and deleted_pls:
            _deleted_playlists_menu()
        else:
            print("Неизвестный пункт. Введи цифру из меню.")
