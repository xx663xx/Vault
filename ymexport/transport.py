from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path

API = "https://api.music.yandex.net"
CLIENT_ID = "23cabbbdc6cd418abb4b39c32c41195d"
# Public application credentials used by the upstream yandex-music device flow.
PUBLIC_CLIENT_SECRET = "53bc75238f0c4d08a118e51fe9203300"
OAUTH = "https://oauth.yandex.ru"


class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ApiError("Сервер перенаправил запрос. Переход с авторизацией запрещен.", code)


class MediaRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = safe_media_url(urllib.parse.urljoin(req.full_url, newurl))
        redirected = super().redirect_request(req, fp, code, msg, headers, url)
        if redirected is not None:
            for key in ("Authorization", "Cookie", "Proxy-Authorization", "Referer"):
                redirected.remove_header(key)
        return redirected


def private_write(path: Path, data: bytes):
    from .platform_utils import safe_chmod

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        temp.replace(path)
        safe_chmod(path, 0o600)
    finally:
        temp.unlink(missing_ok=True)


def dump_json(path, value, *, compact: bool = False):
    if compact:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    else:
        payload = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    private_write(Path(path), payload.encode("utf-8"))


def file_sha256(path):
    checksum = hashlib.sha256()
    with Path(path).open("rb") as source:
        while chunk := source.read(1024 * 1024):
            checksum.update(chunk)
    return checksum.hexdigest()


def scrub(value, token=""):
    """Keep metadata while removing credentials and temporary media links."""
    if isinstance(value, dict):
        result = {}
        for key, val in value.items():
            normalized = re.sub(r"[^a-z]", "", key.lower())
            if any(s in normalized for s in (
                "token", "cookie", "authorization", "password", "secret",
                "downloadinfourl", "directlink", "previewurl", "streamurl",
            )):
                result[key] = "[REDACTED]"
            else:
                result[key] = scrub(val, token)
        return result
    if isinstance(value, list):
        return [scrub(x, token) for x in value]
    if isinstance(value, str):
        if token:
            value = value.replace(token, "[REDACTED]")
        if value.startswith(("https://", "http://")):
            parts = urllib.parse.urlsplit(value)
            if parts.query or parts.fragment or parts.username or parts.password:
                return urllib.parse.urlunsplit((parts.scheme, parts.hostname or "", parts.path, "", ""))
        return value
    return value


class Http:
    def __init__(self, opener=None, sleep=time.sleep, media_opener=None):
        self.opener = opener or urllib.request.build_opener(NoRedirect())
        self.media_opener = media_opener or urllib.request.build_opener(MediaRedirect())
        self.sleep = sleep

    def json(self, url, data=None, headers=None, oauth=False):
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        request = urllib.request.Request(url, data=body, headers=headers or {})
        if body is not None:
            request.add_header("Content-Type", "application/x-www-form-urlencoded")
        for attempt in range(5):
            try:
                with self.opener.open(request, timeout=30) as response:
                    raw = response.read(64 * 1024 * 1024 + 1)
                if len(raw) > 64 * 1024 * 1024:
                    raise ApiError("Ответ сервера слишком большой.")
                result = json.loads(raw)
                if not isinstance(result, (dict, list)):
                    raise ApiError("Неожиданный формат ответа сервера.")
                return result
            except urllib.error.HTTPError as exc:
                if oauth and exc.code == 400:
                    try:
                        return json.loads(exc.read(1024 * 1024))
                    except (ValueError, OSError):
                        raise ApiError("Некорректный ответ авторизации.", exc.code) from None
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 4:
                    messages = {401: "Токен не принят. Выполни вход заново.", 403: "Доступ запрещен сервисом.", 404: "Запись не найдена сервисом."}
                    raise ApiError(messages.get(exc.code, f"Ошибка сервера HTTP {exc.code}."), exc.code) from None
                wait = ((exc.headers.get("Retry-After") if exc.headers else "") or "").strip()
                self.sleep(min(60, max(1, float(wait))) if wait.isdigit() else 2 ** attempt)
            except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError, http.client.HTTPException):
                if attempt == 4:
                    raise ApiError("Не удалось связаться с сервером после пяти попыток.") from None
                self.sleep(2 ** attempt)
            except (ValueError, UnicodeDecodeError):
                raise ApiError("Сервер вернул некорректный JSON.") from None


def start_device_login(http) -> dict:
    """Request a Yandex OAuth device code and validate the verification URL."""
    code = http.json(OAUTH + "/device/code", {
        "client_id": CLIENT_ID, "device_id": secrets.token_hex(8), "device_name": "Vault",
    }, oauth=True)
    required = ("device_code", "user_code", "verification_url", "expires_in")
    if not isinstance(code, dict) or any(not code.get(k) for k in required):
        raise ApiError("Яндекс не выдал код входа. Используй вход по токену из инструкции.")
    verify = urllib.parse.urlsplit(code["verification_url"])
    if verify.scheme != "https" or verify.hostname not in ("ya.ru", "yandex.ru", "passport.yandex.ru", "oauth.yandex.ru"):
        raise ApiError("Яндекс вернул неожиданный адрес подтверждения входа.")
    return code


def poll_device_login(http, code: dict, *, clock=time.monotonic, max_wait: float = 1800.0) -> str:
    """Poll Yandex OAuth token endpoint until the user confirms the device code."""
    deadline = clock() + min(float(code["expires_in"]), float(max_wait))
    interval = max(2.0, float(code.get("interval", 5)))
    while clock() < deadline:
        http.sleep(interval)
        result = http.json(OAUTH + "/token", {
            "grant_type": "device_code", "code": code["device_code"],
            "client_id": CLIENT_ID, "client_secret": PUBLIC_CLIENT_SECRET,
        }, oauth=True)
        if result.get("access_token"):
            return result["access_token"]
        error = result.get("error")
        if error == "slow_down":
            interval += 5
        elif error != "authorization_pending":
            raise ApiError("Вход отклонен или код истек. Запусти вход повторно.")
    raise ApiError("Время подтверждения входа истекло.")


def device_login(http, notify=print, open_browser=True, clock=time.monotonic):
    code = start_device_login(http)
    notify(f"Открой {code['verification_url']} и введи код {code['user_code']}.")
    notify("Подтверди вход в нужный аккаунт Яндекса. Токен вводить в чат не нужно.")
    if open_browser:
        webbrowser.open(code["verification_url"])
    return poll_device_login(http, code, clock=clock)


class Yandex:
    """Only explicitly listed read operations, including the read-only POST /tracks."""
    def __init__(self, token, http=None, delay=0.2):
        self.token = token
        self.http = http or Http()
        self.delay = delay

    def request(self, path, data=None):
        allowed_get = (
            r"/account/status", r"/users/[^/]+/likes/(tracks|playlists)",
            r"/users/[^/]+/playlists/list", r"/users/[^/]+/playlists/[^/]+",
            r"/tracks/[^/]+", r"/tracks/[^/]+/download-info",
        )
        if data is not None:
            allowed = path == "/tracks" and set(data) == {"track-ids"}
        else:
            allowed = any(re.fullmatch(pattern, path) for pattern in allowed_get)
        if not allowed or "?" in path or "#" in path:
            raise ApiError("Запрос отсутствует в списке разрешенных операций чтения.")
        self.http.sleep(self.delay)
        response = self.http.json(API + path, data, {
            "Authorization": "OAuth " + self.token,
            "X-Yandex-Music-Client": "WindowsPhone/3.17",
            "User-Agent": "Vault/0.2",
        })
        if not isinstance(response, dict) or "result" not in response or response.get("error"):
            raise ApiError("Сервис вернул ошибку или неизвестную структуру ответа.")
        return response

    def result(self, path, data=None):
        return self.request(path, data)["result"]


def segment(value):
    return urllib.parse.quote(str(value), safe="")


def safe_media_url(value):
    parts = urllib.parse.urlsplit(value)
    host = parts.hostname or ""
    domains = ("yandex.net", "yandex.ru", "yandex.com", "yandexmusic.net")
    if (parts.scheme not in ("http", "https") or parts.username or parts.password
            or parts.port not in (None, 80, 443)
            or not any(host == d or host.endswith("." + d) for d in domains)):
        raise ApiError("Неожиданный адрес аудиофайла. Загрузка остановлена.")
    return urllib.parse.urlunsplit(("https", host, parts.path, parts.query, ""))


def download_upload(api, track_id, destination):
    """Use only a full, unencrypted download option returned by the source."""
    import xml.etree.ElementTree as ET

    options = api.result("/tracks/" + segment(track_id) + "/download-info")
    if not isinstance(options, list):
        raise ApiError("Неизвестный формат вариантов загрузки.")
    options = [o for o in options if isinstance(o, dict) and o.get("preview") is False
               and o.get("codec") in ("mp3", "aac", "flac", "m4a", "ogg")]
    options.sort(key=lambda o: (o.get("codec") == "flac", o.get("bitrateInKbps") or 0), reverse=True)
    if not options:
        raise ApiError("Сервис не предоставил полный аудиофайл.")
    option = options[0]
    url = safe_media_url(option.get("downloadInfoUrl", ""))
    if not option.get("direct"):
        with api.http.media_opener.open(url, timeout=30) as response:
            xml = response.read(1024 * 1024)
        if b"<!DOCTYPE" in xml.upper() or b"<!ENTITY" in xml.upper():
            raise ApiError("Неподдерживаемый XML ответа загрузки.")
        try:
            tree = ET.fromstring(xml)
            host, path, ts, salt = (tree.findtext(k) for k in ("host", "path", "ts", "s"))
            if not all((host, path, ts, salt)) or not path.startswith("/") or any(c in host for c in "/:@?#"):
                raise ValueError()
            signature = hashlib.md5(("XGRlBW9FXlekgbPrRHuSiA" + path[1:] + salt).encode()).hexdigest()
            url = safe_media_url(f"https://{host}/get-mp3/{signature}/{ts}{path}")
        except (ET.ParseError, ValueError, TypeError):
            raise ApiError("Не удалось разобрать адрес аудиофайла.") from None
    codec = option["codec"]
    destination = Path(destination).with_suffix("." + codec)
    temp = destination.with_name(destination.name + ".part")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    digest = hashlib.sha256()
    size = 0
    try:
        with api.http.media_opener.open(url, timeout=60) as response:
            content_type = response.headers.get("Content-Type", "").lower()
            if any(x in content_type for x in ("text/", "json", "xml")):
                raise ApiError("Вместо аудио сервер вернул другой тип данных.")
            expected = response.headers.get("Content-Length")
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as out:
                while chunk := response.read(1024 * 1024):
                    size += len(chunk)
                    if size > 2 * 1024 ** 3:
                        raise ApiError("Размер аудиофайла превышает 2 ГБ.")
                    digest.update(chunk)
                    out.write(chunk)
        if not size or (expected is not None and int(expected) != size):
            raise ApiError("Аудиофайл загрузился не полностью.")
        temp.replace(destination)
        return {"status": "downloaded", "path": str(destination.name), "bytes": size,
                "sha256": digest.hexdigest(), "codec": codec, "bitrate_kbps": option.get("bitrateInKbps"),
                "original_file_identity": "not_verified"}
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        raise ApiError("Не удалось сохранить полный аудиофайл.") from None
    finally:
        temp.unlink(missing_ok=True)
