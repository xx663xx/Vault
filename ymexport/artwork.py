"""Release artwork resolution: Yandex catalog -> iTunes -> Deezer -> source thumbnail."""
from __future__ import annotations

import io
import ipaddress
import json
import logging
import urllib.parse
import urllib.request
from hashlib import sha256
from pathlib import Path

from .matching import normalize, similarity, title_core
from .sources import artist_match_score, split_artists_list
from .transport import private_write

logger = logging.getLogger("ymexport.artwork")
MAX_COVER_BYTES = 5 * 1024 * 1024


def _validate_public_https_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").strip().lower()
    if (parts.scheme != "https" or not host or parts.username or parts.password
            or parts.port not in (None, 443)):
        raise ValueError("Недопустимый HTTPS-адрес обложки.")
    if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("Локальный адрес обложки запрещен.")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return url
    if not ip.is_global:
        raise ValueError("Приватный IP-адрес обложки запрещен.")
    return url


class _SafeHttpsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = _validate_public_https_url(urllib.parse.urljoin(req.full_url, newurl))
        redirected = super().redirect_request(req, fp, code, msg, headers, target)
        if redirected is not None:
            for key in ("Authorization", "Cookie", "Proxy-Authorization", "Referer"):
                redirected.remove_header(key)
        return redirected


_SAFE_OPENER = urllib.request.build_opener(_SafeHttpsRedirect())


def _normalize_image_bytes(data: bytes, *, crop_square: bool = False) -> tuple[bytes, str]:
    """Ensure cover is valid JPEG or PNG, converting WebP and optionally center-cropping 16:9 thumbnails."""
    if not crop_square and data.startswith(b"\xff\xd8\xff"):
        return data, ".jpg"
    if not crop_square and data.startswith(b"\x89PNG\r\n\x1a\n"):
        return data, ".png"
    from PIL import Image

    with Image.open(io.BytesIO(data)) as img:
        img = img.convert("RGB")
        w, h = img.size
        if crop_square and w > h and (w / h) >= 1.25:
            side = h
            left = (w - side) // 2
            img = img.crop((left, 0, left + side, side))
        if max(img.size) > 1200:
            img.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92)
        return buf.getvalue(), ".jpg"


def prepare_local_cover(src_path: Path, directory: Path) -> Path:
    """Validate and normalize a user-supplied local cover image (JPEG/PNG/WebP) into covers_dir."""
    path = Path(src_path)
    data = path.read_bytes()
    if not data or len(data) > MAX_COVER_BYTES:
        raise ValueError("Размер файла обложки недопустим (максимум 5 МБ).")
    normalized, suffix = _normalize_image_bytes(data, crop_square=False)
    key = sha256(normalized).hexdigest()
    target = Path(directory) / (key + suffix)
    if not target.is_file():
        private_write(target, normalized)
    return target


def download_image(url: str, directory: Path, *, crop_square: bool = False) -> Path:
    _validate_public_https_url(url)
    key = sha256((url + ("#sq" if crop_square else "")).encode("utf-8")).hexdigest()
    prefix = directory / key
    for suffix in (".jpg", ".png"):
        if prefix.with_suffix(suffix).is_file():
            return prefix.with_suffix(suffix)
    req = urllib.request.Request(url, headers={"User-Agent": "Vault/0.2"})
    with _SAFE_OPENER.open(req, timeout=15) as resp:
        data = resp.read(MAX_COVER_BYTES + 1)
    if len(data) > MAX_COVER_BYTES:
        raise ValueError("Обложка превышает 5 МБ.")
    normalized, suffix = _normalize_image_bytes(data, crop_square=crop_square)
    target = prefix.with_suffix(suffix)
    private_write(target, normalized)
    return target


def yandex_cover_from_state(state: dict, album: str, artists: list[str]) -> str:
    """Reuse saved Yandex coverUri if another track in state.json shares the same album."""
    if not album:
        return ""
    norm_album = normalize(album)
    for record in (state.get("tracks") or {}).values():
        meta = record.get("metadata") or {}
        uri = meta.get("album_cover_uri") or ""
        if not uri:
            continue
        if normalize(meta.get("album", "")) == norm_album:
            if not artists or artist_match_score(artists, meta.get("artists") or []) >= 0.7:
                return uri
    return ""


def yandex_cover_from_album_search(client, album: str, artists: list[str]) -> str:
    if not client or not album:
        return ""
    query = " ".join([*(artists[:1]), album]).strip()
    try:
        albums = client.search_albums(query)
    except Exception:
        return ""
    for item in albums[:5]:
        if not isinstance(item, dict) or not item.get("coverUri"):
            continue
        if similarity(album, item.get("title", "")) >= 0.90:
            alb_artists = [a.get("name", "") for a in (item.get("artists") or []) if isinstance(a, dict)]
            if not artists or not alb_artists or artist_match_score(artists, alb_artists) >= 0.75:
                return item["coverUri"]
    return ""


def _http_json(url: str) -> dict:
    _validate_public_https_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "Vault/0.2"})
    with _SAFE_OPENER.open(req, timeout=12) as resp:
        return json.loads(resp.read(4 * 1024 * 1024))


def _album_preference_bonus(expected_album: str, cand_album: str, track_title_core: str) -> float:
    alb_sc = similarity(expected_album, cand_album) if expected_album else 0.0
    if alb_sc >= 0.85:
        return 0.40 + 0.15 * alb_sc
    norm_cand = normalize(cand_album)
    # Prefer the track's own single/EP release over unrelated compilations when the exact album is gone.
    if track_title_core and track_title_core in norm_cand:
        return 0.20
    if any(w in norm_cand for w in ("yearbook", "greatest hits", "best of", "compilation", "essential")):
        return -0.10
    return 0.05 * alb_sc


def itunes_artwork_url(source: dict) -> str:
    artists = split_artists_list(source.get("artists") or source.get("artist") or [])
    title = source.get("title", "")
    album = source.get("album", "")
    dur_ms = source.get("duration_ms") or 0
    if not title:
        return ""
    term = " ".join([*(artists[:2]), title]).strip()
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(
        {"term": term, "entity": "song", "limit": 8}
    )
    try:
        results = _http_json(url).get("results") or []
    except Exception:
        return ""
    stitle = title_core(title, source.get("version", ""))
    best = None
    for item in results:
        if not isinstance(item, dict) or not item.get("artworkUrl100"):
            continue
        cand_ms = item.get("trackTimeMillis") or 0
        if dur_ms and cand_ms and abs(cand_ms - dur_ms) > max(4000, dur_ms * 0.03):
            continue
        t_sc = similarity(stitle, title_core(item.get("trackName", "")))
        a_sc = artist_match_score(artists, split_artists_list(item.get("artistName", "")))
        if t_sc < 0.85 or (artists and a_sc < 0.80):
            continue
        bonus = _album_preference_bonus(album, item.get("collectionName", ""), stitle)
        score = 0.45 * t_sc + 0.35 * a_sc + bonus
        if best is None or score > best[0]:
            art = item["artworkUrl100"].replace("100x100bb", "1000x1000bb")
            best = (score, art)
    return best[1] if best else ""


def deezer_artwork_url(source: dict) -> str:
    artists = split_artists_list(source.get("artists") or source.get("artist") or [])
    title = source.get("title", "")
    album = source.get("album", "")
    dur_ms = source.get("duration_ms") or 0
    if not title:
        return ""
    query = " ".join([*(artists[:2]), title]).strip()
    url = "https://api.deezer.com/search?" + urllib.parse.urlencode({"q": query, "limit": 8})
    try:
        results = _http_json(url).get("data") or []
    except Exception:
        return ""
    stitle = title_core(title, source.get("version", ""))
    best = None
    for item in results:
        if not isinstance(item, dict):
            continue
        alb = item.get("album") or {}
        cover = alb.get("cover_xl") or alb.get("cover_big") or ""
        if not cover:
            continue
        cand_ms = (item.get("duration") or 0) * 1000
        if dur_ms and cand_ms and abs(cand_ms - dur_ms) > max(4000, dur_ms * 0.03):
            continue
        t_sc = similarity(stitle, title_core(item.get("title", "")))
        a_sc = artist_match_score(artists, split_artists_list((item.get("artist") or {}).get("name", "")))
        if t_sc < 0.85 or (artists and a_sc < 0.80):
            continue
        bonus = _album_preference_bonus(album, alb.get("title", ""), stitle)
        score = 0.45 * t_sc + 0.35 * a_sc + bonus
        if best is None or score > best[0]:
            best = (score, cover)
    return best[1] if best else ""


def enrich_missing_metadata(source: dict) -> dict:
    """Recover missing duration_ms and album from iTunes/Deezer when Yandex stripped metadata from old gray tracks."""
    from .sources import clean_remix_desc, clean_title_core, ext_version_flags, numbers_in

    artists = split_artists_list(source.get("artists") or source.get("artist") or [])
    title = str(source.get("title") or "").strip()
    version = str(source.get("version") or "").strip()
    album = str(source.get("album") or "").strip()
    if not title or not artists:
        return {}

    stitle = clean_title_core(title, version, album=album)
    snums = numbers_in(stitle)
    sflags = ext_version_flags(title, version, album=album)
    sremix = clean_remix_desc(title, version)
    term = " ".join([*(artists[:2]), title]).strip()

    candidates: list[tuple[float, dict]] = []

    def _consider(cand_title: str, cand_artist_str: str, cand_album: str, cand_dur_ms: int, cand_cover: str, bonus: float = 0.0):
        if not cand_title or not cand_dur_ms or not (40_000 <= cand_dur_ms <= 900_000):
            return
        ctitle = clean_title_core(cand_title)
        if not ctitle or snums != numbers_in(ctitle):
            return
        cflags = ext_version_flags(cand_title)
        if sflags != cflags:
            return
        cremix = clean_remix_desc(cand_title)
        if bool(sremix) != bool(cremix) or (sremix and cremix and similarity(sremix, cremix) < 0.85):
            return
        t_sc = similarity(stitle, ctitle)
        cand_artists = split_artists_list(cand_artist_str)
        a_sc = artist_match_score(artists, cand_artists)
        if t_sc < 0.92 or a_sc < 0.86:
            return
        # Avoid matching a collab track when source is a solo artist.
        if len(artists) == 1 and len(cand_artists) > 1:
            if not any(similarity(artists[0], ca) >= 0.92 for ca in cand_artists[:1]):
                return
        score = 0.50 * t_sc + 0.45 * a_sc + bonus
        candidates.append((score, {
            "duration_ms": int(cand_dur_ms),
            "album": str(cand_album or "").strip(),
            "artwork_url": str(cand_cover or "").strip(),
        }))

    # 1. iTunes
    try:
        url = "https://itunes.apple.com/search?" + urllib.parse.urlencode({"term": term, "entity": "song", "limit": 8})
        for item in (_http_json(url).get("results") or []):
            if not isinstance(item, dict):
                continue
            art = str(item.get("artworkUrl100") or "").replace("100x100bb", "1000x1000bb")
            _consider(
                str(item.get("trackName") or ""),
                str(item.get("artistName") or ""),
                str(item.get("collectionName") or ""),
                int(item.get("trackTimeMillis") or 0),
                art,
                bonus=0.02,
            )
    except Exception as exc:
        logger.debug("iTunes enrich failed for %s: %s", term, exc)

    # 2. Deezer
    try:
        url = "https://api.deezer.com/search?" + urllib.parse.urlencode({"q": term, "limit": 8})
        for item in (_http_json(url).get("data") or []):
            if not isinstance(item, dict):
                continue
            alb = item.get("album") or {}
            cover = alb.get("cover_xl") or alb.get("cover_big") or ""
            _consider(
                str(item.get("title") or ""),
                str((item.get("artist") or {}).get("name") or ""),
                str(alb.get("title") or ""),
                int((item.get("duration") or 0) * 1000),
                cover,
                bonus=0.0,
            )
    except Exception as exc:
        logger.debug("Deezer enrich failed for %s: %s", term, exc)

    if not candidates:
        return {}
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    best_item = dict(candidates[0][1])
    # If multiple high-scoring releases disagree on duration by >12s and we have no album to disambiguate,
    # keep album/artwork but don't lock duration_ms so external search won't reject the right version.
    top_score = candidates[0][0]
    durs = [c[1]["duration_ms"] for c in candidates if c[0] >= top_score - 0.04]
    if not album and durs and (max(durs) - min(durs)) > 12_000:
        best_item.pop("duration_ms", None)
    return best_item


def resolve_artwork(
    source: dict,
    covers_dir: Path,
    *,
    yandex_cover_uri: str = "",
    state: dict | None = None,
    client=None,
    save_yandex_cover=None,
    fallback_thumbnail: str = "",
    fallback_is_youtube: bool = False,
    allow_external: bool = True,
) -> tuple[Path | None, str]:
    """Return (cover_path, cover_source) using Yandex first, then iTunes, Deezer, and source thumbnail."""
    covers_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    artists = split_artists_list(source.get("artists") or source.get("artist") or [])
    album = source.get("album", "")

    # 1. Direct Yandex cover URI (lazy lookup: avoid network album search if direct URI or state already matches).
    yandex_sources = (
        ("yandex_catalog", lambda: yandex_cover_uri),
        ("yandex_state_album", lambda: yandex_cover_from_state(state or {}, album, artists)),
        ("yandex_album_search", lambda: yandex_cover_from_album_search(client, album, artists)),
    )
    if save_yandex_cover is not None:
        for label, getter in yandex_sources:
            uri = getter()
            if uri:
                try:
                    return save_yandex_cover(uri, covers_dir), label
                except Exception as exc:
                    logger.debug("Не удалось сохранить обложку (%s): %s", label, exc)

    # 2. Official release artwork from iTunes, then Deezer (skipped if external lookups are disabled).
    if allow_external:
        for finder, label in ((itunes_artwork_url, "itunes"), (deezer_artwork_url, "deezer")):
            art_url = finder(source)
            if art_url:
                try:
                    return download_image(art_url, covers_dir, crop_square=False), label
                except Exception as exc:
                    logger.debug("Не удалось скачать обложку (%s): %s", label, exc)

    # 3. Fallback to downloaded source thumbnail (square center-crop for 16:9 YouTube thumbnails).
    if fallback_thumbnail:
        try:
            return download_image(fallback_thumbnail, covers_dir, crop_square=fallback_is_youtube), "source_thumbnail"
        except Exception as exc:
            logger.debug("Не удалось скачать превью источника: %s", exc)

    return None, ""
