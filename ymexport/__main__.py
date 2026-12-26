from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .archive import Snapshot, validate_snapshot
from .exporter import Exporter
from .logging_utils import configure_logging
from .paths import PROJECT_ROOT, TOKEN_FILE
from .platform_utils import file_lock, safe_umask
from .storage import LockBusyError, read_yandex_token
from .transport import ApiError, Http, Yandex, device_login, dump_json

PROJECT = PROJECT_ROOT


@contextmanager
def locked(path):
    try:
        with file_lock(Path(path) / ".lock"):
            yield
    except BlockingIOError:
        raise LockBusyError("Этот снимок уже обрабатывается другим процессом.") from None


def token_for(args):
    if args.token_prompt:
        if not sys.stdin.isatty():
            raise ApiError("Скрытый ввод токена доступен только в локальном терминале.")
        token = getpass.getpass("Токен Яндекс Музыки (ввод скрыт): ").strip()
    elif args.login or not TOKEN_FILE.exists():
        token = device_login(Http(), open_browser=not args.no_browser)
        dump_json(TOKEN_FILE, {"access_token": token})
        print("Вход подтвержден. Токен сохранен только в локальном файле с правами 600.")
    else:
        return read_yandex_token(TOKEN_FILE)
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ApiError("Токен пуст или имеет неверный формат.")
    return token


def run_login(args) -> int:
    if args.token_prompt:
        if not sys.stdin.isatty():
            raise ApiError("Скрытый ввод токена доступен только в локальном терминале.")
        token = getpass.getpass("Токен Яндекс Музыки (ввод скрыт): ").strip()
    else:
        token = device_login(Http(), open_browser=not args.no_browser)
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ApiError("Токен пуст или имеет неверный формат.")
    status = Yandex(token).result("/account/status")
    account = (status.get("account") or {}) if isinstance(status, dict) else {}
    uid = account.get("uid")
    if not uid:
        raise ApiError("Не удалось подтвердить аккаунт Яндекс Музыки.")
    dump_json(TOKEN_FILE, {"access_token": token})
    login_name = account.get("login") or str(uid)
    print(f"Вход подтвержден ({login_name}, uid={uid}). Токен сохранен локально в .local/yandex-token.json с правами 600.")
    return 0


def main(argv=None):
    safe_umask(0o077)
    configure_logging()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if not raw_argv:
        from .cli_menu import run_interactive_menu
        return run_interactive_menu()
    cmd, rest = raw_argv[0], raw_argv[1:]
    if cmd == "menu":
        from .cli_menu import run_interactive_menu
        return run_interactive_menu()
    if cmd in ("update", "monitor"):
        from .monitor import main as monitor_main
        return monitor_main(rest)
    if cmd == "restore":
        from .restore import main as restore_main
        return restore_main(rest)
    if cmd == "scheduler":
        from .scheduler import main as scheduler_main
        return scheduler_main(rest)
    if cmd == "schedule":
        from .os_scheduler import install_scheduler, uninstall_scheduler
        sub = rest[0] if rest else ""
        if sub == "install":
            ok, msg = install_scheduler()
            print(msg)
            return 0 if ok else 1
        if sub == "uninstall":
            ok, msg = uninstall_scheduler()
            print(msg)
            return 0 if ok else 1
        print("Использование: python3 -m ymexport schedule [install|uninstall]")
        return 1
    if cmd == "telegram":
        from .telegram_notify import main as telegram_main
        return telegram_main(rest)
    if cmd == "doctor":
        from .doctor import main as doctor_main
        return doctor_main(rest)

    parser = argparse.ArgumentParser(
        prog="ymexport",
        description="Vault – локальный мониторинг каталога и автовосстановление пропавших треков Яндекс Музыки.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("menu", help="Открыть интерактивное меню управления и настроек (по умолчанию без аргументов)")
    login_cmd = commands.add_parser("login", help="Войти в Яндекс Музыку и сохранить локальный токен")
    login_cmd.add_argument("--token-prompt", action="store_true", help="Ввести готовый OAuth-токен скрытым вводом")
    login_cmd.add_argument("--no-browser", action="store_true", help="Показать ссылку входа без открытия браузера")
    commands.add_parser("doctor", help="Проверить Python, зависимости, FFmpeg и локальный токен")
    commands.add_parser("update", help="Обновить каталог и запустить конвейер восстановления")
    commands.add_parser("restore", help="Управление восстановлением треков (--status, --apply, --enable-auto и др.)")
    commands.add_parser("schedule", help="Установить или удалить фоновый автозапуск ОС (install | uninstall)")
    commands.add_parser("scheduler", help="Запуск проверки по расписанию (--force для принудительного запуска)")
    commands.add_parser("telegram", help="Настройка, проверка и интерактивный режим Telegram-бота (--setup, --bot, --poll)")

    export = commands.add_parser("export", help="Экспортировать медиатеку в архив JSON/CSV/SQLite")
    export.add_argument("--output", type=Path, help="Новая папка снимка")
    export.add_argument("--resume", type=Path, help="Продолжить незавершенный снимок")
    export.add_argument("--login", action="store_true", help="Выполнить вход заново")
    export.add_argument("--token-prompt", action="store_true", help="Ввести готовый токен скрытым вводом")
    export.add_argument("--no-browser", action="store_true", help="Показать адрес входа без открытия браузера")
    export.add_argument("--playlist", action="append", default=[], metavar="OWNER:KIND", help="Дополнительный плейлист")

    demo = commands.add_parser("demo", help="Создать пример архива без сети и входа")
    demo.add_argument("--output", type=Path)

    check = commands.add_parser("check", help="Проверить целостность локального архива без сети")
    check.add_argument("path", type=Path)

    args = parser.parse_args(raw_argv)
    try:
        if args.command == "login":
            return run_login(args)
        if args.command == "check":
            result = validate_snapshot(args.path)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["integrity_ok"] and result["source_summary"]["structure_complete"] else 2
        if args.command == "export" and args.output and args.resume:
            raise ApiError("Выбери новую папку --output или продолжение --resume.")
        extras = []
        for item in getattr(args, "playlist", []):
            parts = item.split(":")
            if len(parts) != 2 or not all(parts):
                raise ApiError("Плейлист указывается в формате OWNER:KIND.")
            extras.append(tuple(parts))
        resume = getattr(args, "resume", None)
        folder = resume or args.output or PROJECT / "exports" / (
            ("demo-" if args.command == "demo" else "snapshot-")
            + datetime.now().strftime("%Y%m%d-%H%M%S-")
            + uuid.uuid4().hex[:6]
        )
        folder = folder.resolve()
        if folder.exists() and not resume:
            raise ApiError("Папка уже существует. Для продолжения используй --resume.")
        if resume and (not folder.is_dir() or not (folder / "requests.json").exists()):
            raise ApiError("В указанной папке нет начатого снимка.")
        folder.mkdir(parents=True, exist_ok=bool(resume), mode=0o700)
        with locked(folder):
            dump_json(folder / "RUNNING.json", {"status": "in_progress", "pid": os.getpid()})
            if args.command == "demo":
                from .demo import DemoApi
                api = DemoApi()
                print("Демонстрация на искусственных данных. Запросов к аккаунтам нет.")
            else:
                print("Экспорт работает только на чтение. Лайки и плейлисты не меняются.")
                api = Yandex(token_for(args))
            snapshot = Snapshot(folder, api.token)
            result = Exporter(api, snapshot, include_audio=False, extra_playlists=extras).run()
            (folder / "RUNNING.json").unlink()
            manifest_file = folder / "manifest.json"
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            manifest["files"].pop("RUNNING.json", None)
            dump_json(manifest_file, manifest)
        verified = validate_snapshot(folder)
        print("\nАрхив сохранен: " + str(folder))
        print("Отчет: " + str(folder / "report.html"))
        summary = result["summary"]
        print(f"Лайков: {summary['liked_occurrences']}; плейлистов: {summary['playlists']}; серых записей: {summary['unavailable_occurrences']}.")
        if not verified["integrity_ok"] or not summary["structure_complete"]:
            print("Экспорт требует проверки. Открой отчет; частичная выгрузка не считается полной.")
            return 2
        print("Порядок, число сохраненных исходных записей и контрольные суммы проверены.")
        return 0
    except KeyboardInterrupt:
        print("\nОстановлено. Данные сохранены локально. Для экспорта используй --resume.", file=sys.stderr)
        return 130
    except (ApiError, OSError, ValueError, KeyError, TypeError) as exc:
        message = str(exc) if isinstance(exc, ApiError) else "Не удалось прочитать или записать данные. Проверь папку и формат файлов."
        print("Ошибка: " + message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
