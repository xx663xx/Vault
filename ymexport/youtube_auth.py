"""User-triggered local clipboard import. Never prints or returns credentials."""
import json
import re
import subprocess
import webbrowser
from pathlib import Path

from .transport import ApiError, dump_json


def parse_headers(raw):
    from ytmusicapi import setup

    text = raw.strip()
    headers_match = re.search(r'["\']headers["\']\s*:\s*\{', text)
    try:
        if headers_match:
            value = json.JSONDecoder().raw_decode(text[headers_match.end() - 1:])[0]
        elif text.startswith("{"):
            value = json.loads(text)
        else:
            value = json.loads(setup(headers_raw=text))
        value = {k.lower(): v for k, v in value.items()}
    except Exception:
        raise ApiError("Не удалось разобрать заголовки. Скопируй Request Headers запроса browse из YouTube Music.") from None
    if not value.get("cookie") or not value.get("x-goog-authuser"):
        raise ApiError("В скопированных заголовках нет данных входа YouTube Music.")
    origin = value.get("origin") or value.get("x-origin")
    if origin and origin != "https://music.youtube.com":
        raise ApiError("Это заголовки другого сайта. Нужен запрос music.youtube.com.")
    keep = {"cookie", "authorization", "x-goog-authuser", "x-goog-visitor-id", "user-agent", "accept", "content-type"}
    result = {k: v for k, v in value.items() if k in keep}
    result["x-origin"] = "https://music.youtube.com"
    return result


def connect(path):
    from ytmusicapi import YTMusic

    print("Открою YouTube Music. Войди в нужный аккаунт Google.")
    print("1. Нажми Cmd+Option+I и открой вкладку Network.")
    print("2. В фильтре введи browse, затем открой раздел Библиотека на сайте.")
    print("3. Выбери запрос music.youtube.com/youtubei/v1/browse со статусом 200.")
    print("4. В Headers скопируй раздел Request Headers целиком.")
    print("Можно также выбрать Copy as fetch (Node.js) в меню запроса.")
    print("Данные входа вставлять в чат не нужно: программа прочитает их из буфера только после Enter.")
    webbrowser.open("https://music.youtube.com")
    input("Когда скопируешь нужные заголовки, нажми Enter здесь: ")
    raw = subprocess.run(["pbpaste"], capture_output=True, text=True, check=True).stdout
    headers = parse_headers(raw)
    # Validate with a read request before persisting any credentials.
    try:
        client = YTMusic(json.dumps(headers))
        account = client.get_account_info()
        if not isinstance(account, dict) or not account.get("accountName"):
            raise ValueError()
    except Exception:
        raise ApiError("YouTube Music не подтвердил вход. Заголовки не сохранены; попробуй другой запрос browse.") from None
    dump_json(Path(path), headers)
    print("YouTube Music подключен. Данные входа сохранены только локально с правами 600.")
    print("Лайки и плейлисты не изменялись. Тест порядка еще не запускался.")
