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
from .paths import PROJECT_ROOT, TOKEN_FILE
from .platform_utils import file_lock, safe_umask
from .transport import ApiError, Http, Yandex, device_login, dump_json

PROJECT = PROJECT_ROOT


@contextmanager
def locked(path):
    try:
        with file_lock(Path(path) / ".lock"):
            yield
    except BlockingIOError:
        raise ApiError("Этот снимок уже обрабатывается другим процессом.") from None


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
        token = json.loads(TOKEN_FILE.read_text(encoding="utf-8")).get("access_token", "")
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
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Delegate standalone subcommands cleanly so their full flag sets work unchanged.
    if raw_argv:
        cmd, rest = raw_argv[0], raw_argv[1:]
        if cmd in ("update", "monitor"):
            from .monitor import main as monitor_main
            return monitor_main(rest)
        if cmd == "restore":
            from .restore import main as restore_main
            return restore_main(rest)
        if cmd == "scheduler":
            from .scheduler import main as scheduler_main
            return scheduler_main(rest)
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
    login_cmd = commands.add_parser("login", help="Войти в Яндекс Музыку и сохранить локальный токен")
    login_cmd.add_argument("--token-prompt", action="store_true", help="Ввести готовый OAuth-токен скрытым вводом")
    login_cmd.add_argument("--no-browser", action="store_true", help="Показать ссылку входа без открытия браузера")
    commands.add_parser("doctor", help="Проверить Python, зависимости, FFmpeg и локальный токен")
    commands.add_parser("update", help="Обновить каталог и запустить конвейер восстановления")
    commands.add_parser("restore", help="Управление восстановлением треков (--status, --apply, --enable-auto и др.)")
    commands.add_parser("scheduler", help="Запуск проверки по расписанию (--force для принудительного запуска)")
    commands.add_parser("telegram", help="Настройка и проверка Telegram-уведомлений (--setup, --test, --disable)")
    export = commands.add_parser("export", help="Экспортировать медиатеку в архив JSON/CSV/SQLite")
    export.add_argument("--output", type=Path, help="Новая папка снимка")
    export.add_argument("--resume", type=Path, help="Продолжить незавершенный снимок")
    export.add_argument("--login", action="store_true", help="Выполнить вход заново")
    export.add_argument("--token-prompt", action="store_true", help="Ввести готовый токен скрытым вводом")
    export.add_argument("--no-browser", action="store_true", help="Показать адрес входа без открытия браузера")
    export.add_argument("--playlist", action="append", default=[], metavar="OWNER:KIND", help="Дополнительный плейлист, если он не попал в списки API")
    demo = commands.add_parser("demo", help="Создать пример без сети и входа")
    demo.add_argument("--output", type=Path)
    check = commands.add_parser("check", help="Проверить целостность локального архива без сети")
    check.add_argument("path", type=Path)
    match = commands.add_parser("match", help="Искать кандидатов YouTube Music без изменения аккаунта")
    match.add_argument("path", type=Path)
    match.add_argument("--output", type=Path, required=True)
    match.add_argument("--limit", type=int, default=30)
    match.add_argument("--all", action="store_true")
    match.add_argument("--workers", type=int, choices=range(1, 5), default=1, help="Число параллельных треков (1–4)")
    commands.add_parser("youtube-auth", help="Подключить YouTube Music через локальный буфер обмена")
    plan = commands.add_parser("transfer-plan", help="Создать локальный план без входа и изменений аккаунта")
    plan.add_argument("path", type=Path)
    plan.add_argument("--matches", type=Path, required=True)
    plan.add_argument("--decisions", type=Path)
    plan.add_argument("--output", type=Path, required=True)
    prepare = commands.add_parser("transfer-prepare", help="Сохранить исходное состояние YouTube только чтением")
    prepare.add_argument("plan", type=Path)
    prepare.add_argument("--output", type=Path, required=True)
    for name, help_text in (("transfer-apply", "Применить подтвержденный перенос"), ("transfer-rollback", "Отменить изменения переноса")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("path", type=Path)
        command.add_argument("--confirm", help="Код из предварительного просмотра; без кода записи нет")
    rollback_ui = commands.add_parser("transfer-rollback-ui", help="Выбрать перенос и подтвердить откат в локальном терминале")
    rollback_ui.add_argument("--root", type=Path, default=PROJECT / "transfers")
    args = parser.parse_args(raw_argv)
    try:
        if args.command == "login":
            return run_login(args)
        if args.command.startswith("transfer-"):
            from .transfer import Migration, build_plan, read_json

            def youtube_client():
                from ytmusicapi import YTMusic
                auth = PROJECT / ".local" / "youtube-browser.json"
                if not auth.is_file():
                    raise ApiError("Сначала подключи YouTube локально командой: python3 -m ymexport youtube-auth")
                try:
                    return YTMusic(str(auth))
                except Exception:
                    raise ApiError("Не удалось открыть локальные данные входа YouTube Music.") from None

            if args.command == "transfer-rollback-ui":
                if not sys.stdin.isatty():
                    raise ApiError("Выбор отката доступен только в локальном терминале.")
                candidates = []
                for path in sorted(args.root.glob("*/journal.json")):
                    saved = read_json(path)
                    if saved.get("schema") == 1 and saved.get("status") != "rolled_back":
                        candidates.append(path.parent)
                        print(f"{len(candidates)}. {path.parent.name} – {saved['account']['channel_handle']}, статус {saved['status']}, плейлистов {len(saved['playlists'])}, оценок {len(saved['ratings'])}")
                if not candidates:
                    print("Нет начатых переносов для отката. Аккаунт не изменен.")
                    return 0
                choice = input("Номер переноса (Enter – отмена): ").strip()
                if not choice:
                    return 0
                if not choice.isdecimal() or not 1 <= int(choice) <= len(candidates):
                    raise ApiError("Неверный номер переноса.")
                folder = candidates[int(choice) - 1]
                preview = Migration(None, folder).preview()
                print("Будут сняты поставленные программой лайки и удалены созданные ею плейлисты. Прежние объекты аккаунта не меняются.")
                print("Папка журнала: " + str(folder.resolve()))
                if preview["pending"]:
                    print("Есть неподтвержденная операция. Возможен отказ от автоматического отката до ручной проверки журнала.")
                if input("Для подтверждения напиши ОТМЕНИТЬ (Enter – выход): ").strip() != "ОТМЕНИТЬ":
                    print("Откат не запущен.")
                    return 0
                result = Migration(youtube_client(), folder).rollback(preview["rollback_confirmation"])
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 2 if result.get("conflicts") else 0
            if args.command == "transfer-plan":
                if args.output.exists():
                    raise ApiError("Папка плана уже существует. Выбери новую.")
                decisions = read_json(args.decisions) if args.decisions else None
                result = build_plan(args.path, args.matches, decisions)
                args.output.mkdir(parents=True, mode=0o700)
                dump_json(args.output / "plan.json", result)
                template = {"tracks": {r["track_id"]: {"video_id": r["proposed_video_id"], "reviewed": False} for r in result["unresolved"]},
                            "acknowledge_source_issues": False, "acknowledge_like_collisions": False, "allow_dislike_changes": False}
                dump_json(args.output / "decisions-template.json", template)
                print(json.dumps({"ready": result["ready"], "unresolved": len(result["unresolved"]), "blockers": result["blockers"],
                                  "plan": str((args.output / "plan.json").resolve()), "account_writes": 0}, ensure_ascii=False, indent=2))
                return 0
            if args.command == "transfer-prepare":
                # Validate locally before even loading authentication.
                from .transfer import validate_plan
                plan_value = read_json(args.plan)
                validate_plan(plan_value)
                result = Migration(youtube_client(), args.output).prepare(plan_value)
            else:
                migration = Migration(youtube_client() if args.confirm else None, args.path)
                if not args.confirm:
                    result = migration.preview()
                    result["account_writes"] = 0
                    result["instruction"] = "Проверь журнал. Для записи нужен --confirm с кодом соответствующей операции."
                elif args.command == "transfer-apply":
                    result = migration.apply(args.confirm)
                else:
                    result = migration.rollback(args.confirm)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 2 if result.get("conflicts") else 0
        if args.command == "youtube-auth":
            from .youtube_auth import connect
            connect(PROJECT / ".local" / "youtube-browser.json")
            return 0
        if args.command == "match":
            from .matching import Matcher
            from ytmusicapi import YTMusic
            if args.limit < 1:
                raise ApiError("Число треков должно быть положительным.")
            args.output.mkdir(parents=True, exist_ok=True, mode=0o700)
            with locked(args.output):
                summary = Matcher(None, args.output, client_factory=YTMusic).run(args.path, limit=None if args.all else args.limit, workers=args.workers)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            print("Отчет: " + str(args.output.resolve() / "report.html"))
            return 0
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
        folder = resume or args.output or PROJECT / "exports" / (("demo-" if args.command == "demo" else "snapshot-") + datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6])
        folder = folder.resolve()
        if folder.exists() and not resume:
            raise ApiError("Папка уже существует. Для продолжения используй --resume.")
        if resume and (not folder.is_dir() or not (folder / "requests.json").exists()):
            raise ApiError("В указанной папке нет начатого снимка.")
        folder.mkdir(parents=True, exist_ok=bool(resume), mode=0o700)
        with locked(folder):
            # Write a marker before auth/network to distinguish unfinished archives.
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
            # RUNNING is deliberately not part of the integrity manifest.
            manifest_file = folder / "manifest.json"
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            manifest["files"].pop("RUNNING.json", None)
            dump_json(manifest_file, manifest)
        verified = validate_snapshot(folder)
        print("\nАрхив сохранен: " + str(folder))
        print("Отчет: " + str(folder / "report.html"))
        summary = result["summary"]
        print(f"Лайков: {summary['liked_occurrences']}; плейлистов: {summary['playlists']}; серых записей: {summary['unavailable_occurrences']}.")
        print(f"Без полных метаданных: {summary['unidentified_occurrences']}; записей для поиска в YouTube Music: {summary['catalog_search_items']}.")
        if not verified["integrity_ok"] or not summary["structure_complete"]:
            print("Экспорт требует проверки. Открой отчет; частичная выгрузка не считается полной.")
            return 2
        print("Порядок, число сохраненных исходных записей и контрольные суммы проверены.")
        return 0
    except KeyboardInterrupt:
        if args.command == "match":
            print("\nПоиск остановлен. Сохраненные результаты остаются в кеше. Повтори ту же команду для продолжения.", file=sys.stderr)
        else:
            print("\nОстановлено. Данные сохранены локально. Для экспорта используй --resume; для начатого переноса проверь journal.json перед откатом.", file=sys.stderr)
        return 130
    except ImportError:
        print("Нужно окружение с ytmusicapi. Используй .venv/bin/python из папки проекта.", file=sys.stderr)
        return 1
    except (ApiError, OSError, ValueError, KeyError, TypeError) as exc:
        # Do not print arbitrary exceptions that could include server URLs or credentials.
        message = str(exc) if isinstance(exc, ApiError) else "Не удалось прочитать или записать данные. Проверь папку и формат файлов."
        print("Ошибка: " + message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
