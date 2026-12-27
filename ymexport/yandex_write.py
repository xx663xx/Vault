"""Explicit read/search/write client for Yandex Music restoration."""
from __future__ import annotations

import http.client
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from .exporter import base_id, is_upload
from .transport import API, ApiError, Http, NoRedirect, Yandex, safe_media_url, segment


def safe_upload_url(value: str) -> str:
    parts = urllib.parse.urlsplit(value)
    host = parts.hostname or ""
    domains = ("yandex.net", "yandex.ru", "yandex.com", "yandexmusic.net")
    if (parts.scheme != "https" or parts.username or parts.password
            or parts.port not in (None, 443, 8443)
            or not any(host == d or host.endswith("." + d) for d in domains)):
        raise ApiError("Неожиданный адрес загрузки файла.")
    return value


def encode_multipart(field_name: str, filename: str, payload: bytes, content_type: str = "audio/mpeg"):
    boundary = "----YandexRestore" + uuid.uuid4().hex
    safe_name = filename.replace('"', "").replace("\r", "").replace("\n", "")
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return head + payload + tail, f"multipart/form-data; boundary={boundary}"


class YandexWriteClient:
    """Wraps read-only Yandex client and adds explicitly scoped search/write methods."""

    def __init__(self, token: str, http: Http | None = None, delay: float = 0.25, sleep=time.sleep):
        self.token = token
        self.http = http or Http(sleep=sleep)
        self.read_api = Yandex(token, http=self.http, delay=delay)
        self.delay = delay
        self.sleep = sleep

    def _headers(self, extra: dict | None = None) -> dict:
        headers = {
            "Authorization": "OAuth " + self.token,
            "X-Yandex-Music-Client": "YandexMusicDesktopAppMacOS/5.52.0",
            "User-Agent": "Vault/0.2",
        }
        if extra:
            headers.update(extra)
        return headers

    def _call(self, method: str, path: str, *, params: dict | None = None,
              form: dict | None = None, json_body: dict | None = None,
              raw_json: bool = False, retry_on_error: bool = True):
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        url = API + path + query
        body = None
        headers = self._headers()
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        elif form is not None:
            body = urllib.parse.urlencode(form).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif method == "POST":
            body = b""
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        self.sleep(self.delay)
        max_attempts = 5 if retry_on_error else 2
        for attempt in range(max_attempts):
            try:
                with self.http.opener.open(request, timeout=30) as response:
                    raw = response.read(32 * 1024 * 1024 + 1)
                if len(raw) > 32 * 1024 * 1024:
                    raise ApiError("Ответ сервера слишком большой.")
                if not raw:
                    return None
                parsed = json.loads(raw)
                if raw_json:
                    return parsed
                if isinstance(parsed, dict) and parsed.get("error"):
                    raise ApiError(f"Ошибка API Яндекса: {parsed.get('error')}")
                if isinstance(parsed, dict) and "result" in parsed:
                    return parsed["result"]
                return parsed
            except urllib.error.HTTPError as exc:
                retryable = (429, 500, 502, 503, 504) if retry_on_error else (429,)
                if exc.code not in retryable or attempt == max_attempts - 1:
                    detail = ""
                    try:
                        detail = exc.read(4096).decode("utf-8", errors="ignore")[:300]
                    except OSError:
                        pass
                    messages = {
                        401: "Токен не принят. Выполни вход заново.",
                        403: "Доступ запрещен сервисом.",
                        404: "Запись не найдена сервисом.",
                    }
                    msg = messages.get(exc.code, f"Ошибка сервера HTTP {exc.code}.")
                    if detail and exc.code not in messages:
                        msg += f" {detail}"
                    raise ApiError(msg, exc.code) from None
                wait = ((exc.headers.get("Retry-After") if exc.headers else "") or "").strip()
                self.sleep(min(60, max(1, float(wait))) if wait.isdigit() else 2 ** attempt)
            except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError,
                    OSError, http.client.HTTPException):
                if not retry_on_error or attempt == max_attempts - 1:
                    raise ApiError("Не удалось связаться с сервером после повторных попыток.") from None
                self.sleep(2 ** attempt)
            except (ValueError, UnicodeDecodeError):
                raise ApiError("Сервер вернул некорректный JSON.") from None

    # --- Read helpers (delegated to read-only client where possible) ---

    def result(self, path: str, data: dict | None = None):
        return self.read_api.result(path, data)

    def account_uid(self) -> str:
        account = self.read_api.result("/account/status")
        uid = str((account.get("account") or {}).get("uid", ""))
        if not uid:
            raise ApiError("Не удалось получить ID аккаунта.")
        return uid

    def get_playlist(self, owner_uid: str, kind: str) -> dict:
        return self.read_api.result(f"/users/{segment(owner_uid)}/playlists/{segment(kind)}")

    def get_likes(self, uid: str) -> list[dict]:
        data = self.read_api.result(f"/users/{segment(uid)}/likes/tracks")
        library = data.get("library") if isinstance(data, dict) else None
        tracks = library.get("tracks") if isinstance(library, dict) else None
        if not isinstance(tracks, list):
            raise ApiError("Не удалось прочитать список «Мне нравится».")
        return tracks

    def get_track(self, track_id: str) -> list[dict]:
        res = self.read_api.result("/tracks/" + segment(track_id))
        return res if isinstance(res, list) else []

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        res = self.read_api.result("/tracks", {"track-ids": ",".join(track_ids)})
        return res if isinstance(res, list) else []

    # --- Search ---

    def search_tracks(self, text: str, *, page: int = 0, nocorrect: bool = True) -> list[dict]:
        res = self._call("GET", "/search", params={
            "type": "track",
            "text": text,
            "page": page,
            "nocorrect": "true" if nocorrect else "false",
        })
        tracks = res.get("tracks") if isinstance(res, dict) else None
        results = tracks.get("results") if isinstance(tracks, dict) else None
        return [t for t in results if isinstance(t, dict)] if isinstance(results, list) else []

    def search_albums(self, text: str, *, page: int = 0) -> list[dict]:
        res = self._call("GET", "/search", params={
            "type": "album",
            "text": text,
            "page": page,
            "nocorrect": "false",
        })
        albums = res.get("albums") if isinstance(res, dict) else None
        results = albums.get("results") if isinstance(albums, dict) else None
        return [a for a in results if isinstance(a, dict)] if isinstance(results, list) else []

    # --- Playlist & Likes mutations ---

    def create_playlist(self, uid: str, title: str, visibility: str = "private") -> dict:
        res = self._call("POST", f"/users/{segment(uid)}/playlists/create",
                         form={"title": title, "visibility": visibility}, retry_on_error=False)
        if not isinstance(res, dict) or res.get("kind") is None:
            raise ApiError("Не удалось создать плейлист.")
        return res

    def delete_playlist(self, uid: str, kind: str) -> bool:
        try:
            self._call("POST", f"/users/{segment(uid)}/playlists/{segment(kind)}/delete")
        except ApiError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def change_playlist(self, uid: str, kind: str, revision: int, diff: list[dict]) -> dict:
        res = self._call(
            "POST",
            f"/users/{segment(uid)}/playlists/{segment(kind)}/change",
            form={"revision": str(revision), "diff": json.dumps(diff, ensure_ascii=False)},
        )
        if not isinstance(res, dict):
            raise ApiError("Не удалось изменить плейлист.")
        return res

    def like_tracks(self, uid: str, track_refs: list[str]) -> bool:
        self._call(
            "POST",
            f"/users/{segment(uid)}/likes/tracks/add-multiple",
            form={"track-ids": ",".join(track_refs)},
        )
        return True

    def unlike_tracks(self, uid: str, track_refs: list[str]) -> bool:
        self._call(
            "POST",
            f"/users/{segment(uid)}/likes/tracks/remove",
            form={"track-ids": ",".join(track_refs)},
        )
        return True

    # --- UGC upload ---

    def ugc_upload_url(self, uid: str, kind: str, filename: str, visibility: str = "private") -> dict:
        res = self._call(
            "POST",
            "/loader/upload-url",
            params={
                "uid": str(uid),
                "playlist-id": f"{uid}:{kind}",
                "path": filename,
                "visibility": visibility,
            },
            raw_json=True,
            retry_on_error=False,
        )
        if isinstance(res, dict) and "result" in res:
            res = res["result"]
        if isinstance(res, str):
            raise ApiError(f"Яндекс отклонил загрузку: {res}")
        if not isinstance(res, dict) or not res.get("post-target") or not res.get("ugc-track-id"):
            raise ApiError("Сервер не вернул адрес загрузки или ID нового трека.")
        return res

    def ugc_upload_file(self, post_target: str, file_path: Path, filename: str | None = None, *, attempts: int = 3) -> str:
        url = safe_upload_url(post_target)
        path = Path(file_path)
        payload = path.read_bytes()
        body, content_type = encode_multipart("file", filename or path.name, payload, "audio/mpeg")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": content_type, "User-Agent": "Vault/0.2"},
            method="POST",
        )
        opener = urllib.request.build_opener(NoRedirect())
        max_attempts = max(1, int(attempts))
        for attempt in range(max_attempts):
            try:
                with opener.open(request, timeout=180) as response:
                    return response.read(65536).decode("utf-8", errors="ignore")
            except urllib.error.HTTPError as exc:
                if exc.code not in (429, 500, 502, 503, 504) or attempt == max_attempts - 1:
                    raise ApiError(f"Ошибка загрузки файла HTTP {exc.code}.", exc.code) from None
                self.sleep(2 ** attempt)
            except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError,
                    OSError, http.client.HTTPException):
                if attempt == max_attempts - 1:
                    raise ApiError("Не удалось отправить аудиофайл на сервер Яндекса.") from None
                self.sleep(2 ** attempt)
        raise ApiError("Не удалось отправить аудиофайл на сервер Яндекса.")

    def ugc_track_change(self, track_id: str, artist: str, title: str) -> bool:
        self._call("POST", f"/ugc/tracks/{segment(track_id)}/change",
                   json_body={"artist": artist, "title": title})
        return True

    def wait_ugc_playable(self, track_id: str, *, timeout: float = 180.0, interval: float = 3.0) -> dict:
        deadline = time.monotonic() + timeout
        last_track = {}
        while time.monotonic() < deadline:
            tracks = self.get_tracks([track_id])
            for track in tracks:
                if isinstance(track, dict) and base_id(track.get("id", "")) == base_id(track_id):
                    last_track = track
                    state = str(track.get("state") or "").lower()
                    if track.get("available") is True and (not state or state == "playable"):
                        return track
                    if state in ("failed", "error", "rejected", "blocked"):
                        raise ApiError(f"Яндекс не принял загруженный файл (state={state}).")
            self.sleep(interval)
        raise ApiError(f"Загруженный трек {track_id} не стал доступен за {int(timeout)} с "
                       f"(last state={last_track.get('state')}).")

    def verify_track_playable(self, track_id: str) -> dict:
        tracks = self.get_track(track_id)
        match = next((t for t in tracks if isinstance(t, dict) and base_id(t.get("id", "")) == base_id(track_id)), None)
        if not match or match.get("available") is not True or match.get("error"):
            raise ApiError(f"Трек {track_id} недоступен по метаданным API.")
        if is_upload(match):
            state = str(match.get("state") or "").lower()
            if state and state != "playable":
                raise ApiError(f"Загруженный трек {track_id} в состоянии {state}.")
        options = self.read_api.result("/tracks/" + segment(track_id) + "/download-info")
        if not isinstance(options, list):
            raise ApiError(f"Не получен список потоков воспроизведения для {track_id}.")
        full = [o for o in options if isinstance(o, dict) and o.get("preview") is False
                and o.get("downloadInfoUrl")]
        if not full:
            raise ApiError(f"Нет полного аудиопотока для воспроизведения {track_id}.")
        # Validate downloadInfoUrl belongs to Yandex media hosts.
        safe_media_url(full[0]["downloadInfoUrl"])
        return {
            "track": match,
            "stream_options": len(full),
            "best_bitrate_kbps": max((o.get("bitrateInKbps") or 0) for o in full),
        }
