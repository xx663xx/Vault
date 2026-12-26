"""Environment and configuration diagnostics for Vault."""
from __future__ import annotations

import argparse
import importlib
import json
import sys
from pathlib import Path

from .paths import (
    CONFIG_FILE,
    MANUAL_FILES_DIR,
    MONITORING_DIR,
    PROJECT_ROOT,
    REPORTS_DIR,
    RESTORE_QUEUE_DIR,
    TELEGRAM_CREDS_FILE,
    TOKEN_FILE,
    YOUTUBE_COOKIES_FILE,
    configured_timezone,
)
from .platform_utils import IS_WINDOWS, find_executable


REQUIRED_MODULES = (
    ("yt_dlp", "yt-dlp"),
    ("numpy", "numpy"),
    ("scipy", "scipy"),
    ("PIL", "pillow"),
)
OPTIONAL_MODULES = (
    ("curl_cffi", "curl_cffi (улучшает поиск на Bandcamp)"),
    ("yt_dlp_ejs", "yt-dlp-ejs (решение JS-челленджей YouTube)"),
    *((("tzdata", "tzdata (база часовых поясов для Windows)"),) if IS_WINDOWS else ()),
)


def check_environment(*, check_auth: bool = False) -> tuple[bool, list[str]]:
    lines: list[str] = []
    ok = True

    py_ok = sys.version_info >= (3, 11)
    lines.append(
        f"[{'OK' if py_ok else 'FAIL'}] Python {sys.version.split()[0]} ({sys.executable})"
        + ("" if py_ok else " – требуется Python 3.11+")
    )
    ok &= py_ok

    for mod_name, label in REQUIRED_MODULES:
        try:
            importlib.import_module(mod_name)
            lines.append(f"[OK] Python-пакет {label}")
        except ImportError:
            ok = False
            lines.append(f"[FAIL] Не установлен пакет {label} (выполни: pip install -r requirements.txt)")

    for mod_name, label in OPTIONAL_MODULES:
        try:
            importlib.import_module(mod_name)
            lines.append(f"[OK] Python-пакет {label}")
        except ImportError:
            lines.append(f"[WARN] Не установлен дополнительный пакет {label}")

    for tool, required, hint in (
        ("ffmpeg", True, "macOS: brew install ffmpeg | Windows: winget install Gyan.FFmpeg"),
        ("ffprobe", True, "устанавливается вместе с ffmpeg"),
        ("node", False, "рекомендуется для стабильного скачивания с YouTube"),
    ):
        found = find_executable(tool, project_root=PROJECT_ROOT)
        if found:
            lines.append(f"[OK] {tool}: {found}")
        elif required:
            ok = False
            lines.append(f"[FAIL] Не найден {tool} ({hint})")
        else:
            lines.append(f"[WARN] Не найден {tool} ({hint})")

    token_value = ""
    if TOKEN_FILE.is_file():
        try:
            token_value = str(json.loads(TOKEN_FILE.read_text(encoding="utf-8")).get("access_token") or "")
        except (OSError, ValueError):
            token_value = ""
    if token_value and not any(c.isspace() for c in token_value):
        if check_auth:
            from .transport import ApiError, Yandex

            try:
                status = Yandex(token_value).result("/account/status")
                account = (status.get("account") or {}) if isinstance(status, dict) else {}
                uid = account.get("uid") or "?"
                login = account.get("login") or ""
                lines.append(f"[OK] Токен Яндекс Музыки действителен (uid={uid}{', ' + login if login else ''})")
            except ApiError as exc:
                ok = False
                lines.append(f"[FAIL] Токен Яндекс Музыки не прошел проверку: {exc}")
        else:
            lines.append(f"[OK] Локальный токен найден ({TOKEN_FILE.relative_to(PROJECT_ROOT)})")
    else:
        ok = False
        cmd_hint = r"scripts\windows\login.cmd" if IS_WINDOWS else "scripts/macos/login.command"
        lines.append(f"[FAIL] Вход в Яндекс Музыку еще не выполнен (запусти python3 -m ymexport login или {cmd_hint})")

    _, tz_label = configured_timezone(CONFIG_FILE)
    lines.append(f"[INFO] Часовой пояс: {tz_label}")
    lines.append(f"[INFO] Данные: {MONITORING_DIR.relative_to(PROJECT_ROOT)}, {RESTORE_QUEUE_DIR.relative_to(PROJECT_ROOT)}, {MANUAL_FILES_DIR.relative_to(PROJECT_ROOT)}")
    lines.append(f"[INFO] Отчеты: {REPORTS_DIR.relative_to(PROJECT_ROOT)}")

    if TELEGRAM_CREDS_FILE.is_file():
        lines.append("[OK] Telegram-бот настроен")
    else:
        lines.append("[INFO] Telegram-уведомления не настроены (опционально: python3 -m ymexport telegram --setup)")

    if YOUTUBE_COOKIES_FILE.is_file():
        lines.append("[OK] Найдены cookies YouTube (.local/youtube-cookies.txt)")

    return ok, lines


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Проверка окружения и настроек Vault.")
    parser.add_argument("--check-auth", action="store_true", help="Проверить токен Яндекс Музыки через API")
    args = parser.parse_args(argv)
    ok, lines = check_environment(check_auth=args.check_auth)
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
