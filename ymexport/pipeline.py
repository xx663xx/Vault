"""Automated idempotent restoration pipeline with crash recovery ledger."""
from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .archive import now
from .artwork import download_image, resolve_artwork
from .exporter import base_id, is_upload, track_identity
from .monitor import PROJECT, probe_track
from .paths import CONFIG_FILE, YOUTUBE_COOKIES_FILE
from .sources import (
    _humanize_download_error,
    download_external_audio,
    find_yandex_replacement,
    is_transient_network_error,
    search_external_candidates,
    select_best_external_audio,
)
from .transport import ApiError, dump_json
from .yandex_write import YandexWriteClient

CONFIG_PATH = CONFIG_FILE
DEFAULT_CONFIG = {
    "auto_restore_real_playlists": False,
    "timezone": "",
    "schedule_hour": 18,
    "schedule_minute": 0,
    "retry_not_found_days": 3,
    "cleanup_after_restore": True,
    "youtube_cookies_browser": "",
    "auto_update_ytdlp": True,
    "ytdlp_auto_update_days": 30,
    "upgrade_ugc_to_yandex_catalog": True,
    "telegram_enabled": False,
    "telegram_chat_id": "",
}


def load_manual_sources(library_dir: Path) -> dict[str, dict]:
    """Read optional manual-sources.json from data/manual-files (URLs or explicit local audio files)."""
    path = Path(library_dir) / "manual-sources.json"
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    parsed: dict[str, dict] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or key.startswith("_"):
            continue
        tid = base_id(key.strip())
        if not tid:
            continue
        if isinstance(value, str):
            url = value.strip()
            if url.startswith(("https://", "http://")):
                parsed[tid] = {"url": url, "file": "", "cover_url": "", "skip_quality_check": False}
        elif isinstance(value, dict):
            url = str(value.get("url") or "").strip()
            file_ref = str(value.get("file") or "").strip()
            if url.startswith(("https://", "http://")) or file_ref:
                parsed[tid] = {
                    "url": url if url.startswith(("https://", "http://")) else "",
                    "file": file_ref,
                    "cover_url": str(value.get("cover_url") or "").strip(),
                    "skip_quality_check": bool(value.get("skip_quality_check", False)),
                }
    return parsed


def load_restore_config(path: Path = CONFIG_PATH) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {**DEFAULT_CONFIG, **data}
    except (FileNotFoundError, ValueError, OSError):
        pass
    return dict(DEFAULT_CONFIG)


def save_restore_config(config: dict, path: Path = CONFIG_PATH) -> dict:
    merged = {**DEFAULT_CONFIG, **config}
    dump_json(path, merged)
    return merged


def load_ledger(output_dir: Path, account_uid: str) -> dict:
    ledger_path = Path(output_dir) / "restore-state.json"
    if ledger_path.is_file():
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
        if str(data.get("account_uid")) != str(account_uid):
            raise ApiError("Журнал восстановления принадлежит другому аккаунту.")
        data.setdefault("tracks", {})
        data.setdefault("test_runs", {})
        return data
    return {"schema": 1, "account_uid": str(account_uid), "updated_at": now(), "tracks": {}, "test_runs": {}}


def save_ledger(output_dir: Path, ledger: dict) -> None:
    ledger["updated_at"] = now()
    dump_json(Path(output_dir) / "restore-state.json", ledger)


def _destinations_from_event(state: dict, event: dict) -> dict[str, dict]:
    collections = {str(c["id"]): c for c in state.get("collections", [])}
    account_uid = str(state["account_uid"])
    result = {}
    for cid, membership in (event.get("previous_memberships") or {}).items():
        collection = collections.get(cid, {})
        if cid == "likes":
            kind = "likes"
        elif str(collection.get("owner_uid")) == account_uid:
            kind = "owned_playlist"
        else:
            kind = "unwritable_playlist"
        result[cid] = {
            "id": cid,
            "kind": kind,
            "title": membership.get("title") or collection.get("title") or cid,
            "target_positions": list(membership.get("positions") or []),
            "status": "skipped_unwritable" if kind == "unwritable_playlist" else "pending",
        }
    return result


def _merge_destinations(existing: dict[str, dict], fresh: dict[str, dict]) -> dict[str, dict]:
    merged = {}
    for cid, dest in fresh.items():
        old = existing.get(cid)
        if old and old.get("status") == "done":
            merged[cid] = {**dest, **old, "target_positions": old.get("target_positions") or dest["target_positions"]}
        elif old and old.get("kind") == "unwritable_playlist":
            merged[cid] = {**dest, "status": "skipped_unwritable"}
        else:
            merged[cid] = dict(dest)
    for cid, old in existing.items():
        if cid not in merged:
            merged[cid] = dict(old)
    return merged


def _safe_filename(artist: str, title: str, track_id: str) -> str:
    raw = f"{artist} - {title}".strip(" -") or track_id
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")[:120]
    return (cleaned or re.sub(r"[^A-Za-z0-9_-]", "_", track_id)) + ".mp3"


def _track_ref(track_id: str, album_id: str = "") -> dict:
    ref = {"id": str(track_id)}
    if album_id:
        ref["albumId"] = str(album_id)
    return ref


def _like_ref(track_id: str, album_id: str = "") -> str:
    return f"{track_id}:{album_id}" if album_id else str(track_id)


def _find_in_playlist(playlist: dict, copy_track_id: str) -> int | None:
    target = base_id(copy_track_id)
    for idx, ref in enumerate(playlist.get("tracks") or []):
        tid, _ = track_identity(ref)
        if base_id(tid) == target:
            return idx
    return None


def _in_likes(likes: list[dict], copy_track_id: str) -> bool:
    target = base_id(copy_track_id)
    return any(base_id(track_identity(ref)[0]) == target for ref in likes)


def _move_playlist_track(client: YandexWriteClient, uid: str, kind: str,
                         playlist: dict, cur_idx: int, target_idx: int, track_ref: dict) -> dict:
    if cur_idx == target_idx:
        return playlist
    revision = playlist.get("revision")
    diff = [
        {"op": "delete", "from": cur_idx, "to": cur_idx + 1},
        {"op": "insert", "at": target_idx, "tracks": [track_ref]},
    ]
    return client.change_playlist(uid, kind, revision, diff)


def acquire_copy_source(
    client: YandexWriteClient,
    state: dict,
    entry: dict,
    probe_matches: list[dict],
    library_dir: Path,
    output_dir: Path,
    *,
    allow_external: bool = True,
    notify=print,
) -> dict:
    """Resolve either an alternate Yandex catalog track or a verified local MP3 with exact metadata/cover."""
    from .restore import (
        candidate_files,
        catalog_cover_uri,
        cover_index,
        matches,
        matches_isrc,
        probe,
        save_catalog_cover,
        write_mp3,
    )

    track_id = entry["source_track_id"]
    tags = {
        "title": entry["title"],
        "artist": entry["artist"],
        "album": entry["album"],
        "duration_ms": entry["duration_ms"],
        "isrc": entry.get("isrc", ""),
        "year": str(entry.get("year") or ""),
    }
    source_meta = {
        "track_id": track_id,
        "title": entry.get("raw_title") or entry["title"],
        "version": entry.get("version", ""),
        "artists": entry.get("artists") or [entry["artist"]],
        "album": entry["album"],
        "duration_ms": entry["duration_ms"],
        "isrc": entry.get("isrc", ""),
    }

    # 1. Try finding the exact version under another available ID in Yandex Music catalog.
    replacement = find_yandex_replacement(client, source_meta, probe_matches=probe_matches)
    if replacement:
        notify(f"[{track_id}] Найден точный дубликат в Яндексе: ID {replacement['track_id']}")
        entry.update(
            strategy="yandex_catalog",
            source_origin="yandex_catalog",
            source_url=f"https://music.yandex.ru/track/{replacement['track_id']}",
            copy_track_id=replacement["track_id"],
            copy_album_id=replacement.get("album_id", ""),
            match_score=replacement.get("score"),
            status="copy_ready",
            last_error="",
        )
        return entry

    if not all(tags[k] for k in ("title", "artist", "duration_ms")):
        entry.update(status="metadata_incomplete", last_error="Недостаточно метаданных для подбора аудиофайла.")
        return entry

    # Reuse already prepared MP3 only if valid, matches tags, AND passes spectral quality check.
    manual_sources = load_manual_sources(library_dir)
    manual_entry = manual_sources.get(base_id(track_id))
    mp3_name = re.sub(r"[^A-Za-z0-9_-]", "_", track_id) + ".mp3"
    mp3_path = output_dir / mp3_name
    tol_ms = max(3500, int(tags["duration_ms"] * 0.02))
    can_reuse_cache = (
        not manual_entry
        or (manual_entry.get("url") and entry.get("source_origin") == "manual_url" and entry.get("source_url") == manual_entry["url"])
        or (manual_entry.get("file") and entry.get("source_origin") == "manual_file" and entry.get("source_url") == manual_entry["file"])
    )
    if mp3_path.is_file() and can_reuse_cache:
        try:
            existing_info = probe(mp3_path)
            cache_tol = tol_ms
            cache_tags = dict(tags)
            if entry.get("match_mode") in ("unmixed_full_version", "manual_url"):
                actual_ms = float(existing_info["format"].get("duration") or 0) * 1000.0
                if entry.get("match_mode") == "manual_url" and actual_ms >= 5000.0:
                    cache_tags["duration_ms"] = actual_ms
                    cache_tol = 4000
                elif tags["duration_ms"] * 0.85 <= actual_ms <= min(600000.0, tags["duration_ms"] * 2.5):
                    cache_tags["duration_ms"] = actual_ms
                    cache_tol = 4000
            if cover_index(existing_info) is not None and matches(existing_info, cache_tags, duration_tolerance_ms=cache_tol):
                existing_q = entry.get("audio_quality")
                if not existing_q and entry.get("source_origin") != "local_library":
                    from .audio_quality import analyze_audio_quality
                    existing_q = analyze_audio_quality(mp3_path)
                    entry["audio_quality"] = existing_q
                if (
                    not existing_q
                    or existing_q.get("acceptable", True)
                    or entry.get("source_origin") == "local_library"
                    or (manual_entry and manual_entry.get("skip_quality_check"))
                ):
                    entry.update(
                        strategy="ugc_upload",
                        prepared_file=str(mp3_path),
                        status="ready",
                        last_error="",
                    )
                    return entry
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    # 2. Resolve audio file: local library -> manual-sources.json -> SoundCloud / YouTube / Bandcamp via yt-dlp.
    audio_path = None
    audio_info = None
    source_origin = ""
    source_url = ""
    fallback_thumb = ""
    fallback_is_yt = False
    custom_cover_url = ""

    if library_dir.is_dir():
        local_sources = []
        for path in candidate_files(library_dir):
            try:
                local_sources.append((path, probe(path)))
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
        cands = [(p, info) for p, info in local_sources if matches(info, tags)]
        if not cands and tags.get("isrc"):
            cands = [(p, info) for p, info in local_sources if matches_isrc(info, tags)]
        if len(cands) == 1:
            audio_path, audio_info = cands[0]
            source_origin = "local_library"
            source_url = str(audio_path)

    match_mode = "exact"
    if audio_path is None and manual_entry and manual_entry.get("file"):
        manual_file = Path(manual_entry["file"])
        if not manual_file.is_absolute():
            manual_file = Path(library_dir) / manual_file
        if manual_file.is_file():
            try:
                file_info = probe(manual_file)
                actual_dur_s = float(file_info["format"].get("duration") or 0)
                if actual_dur_s < 5.0:
                    raise ValueError("Аудиофайл слишком короткий или поврежден.")
            except Exception as exc:
                entry.update(status="source_not_found", last_error=f"Ручной аудиофайл не прочитался: {exc}")
                return entry
            from .audio_quality import analyze_audio_quality
            q = analyze_audio_quality(manual_file)
            entry["audio_quality"] = q
            if not manual_entry["skip_quality_check"] and not q.get("acceptable", True):
                reasons = ", ".join(q.get("reject_reasons") or []) or "низкое качество звука"
                entry.update(
                    status="low_audio_quality",
                    preview_file=str(manual_file),
                    last_error=f"Файл не прошел проверку качества ({q['quality_score']}/100, {reasons}).",
                )
                return entry
            audio_path = manual_file
            audio_info = file_info
            source_origin = "manual_file"
            source_url = manual_entry["file"]
            custom_cover_url = manual_entry.get("cover_url") or ""
            match_mode = "manual_url"
            entry["match_mode"] = match_mode
            entry["match_score"] = 1.0
            entry["match_delta_s"] = round(abs(actual_dur_s - tags["duration_ms"] / 1000.0), 2)
        else:
            entry.update(status="source_not_found", last_error=f"Указанный ручной файл не найден: {manual_entry['file']}")
            return entry

    if audio_path is None and manual_entry and manual_entry.get("url"):
        manual_url = manual_entry["url"]
        low_url = manual_url.lower()
        platform_hint = (
            "youtube" if ("youtu.be" in low_url or "youtube.com" in low_url)
            else "soundcloud" if "soundcloud.com" in low_url
            else "bandcamp" if "bandcamp.com" in low_url
            else "manual_url"
        )
        notify(f"[{track_id}] Скачиваю по ручной ссылке из manual-sources.json: {manual_url}")
        dl_dir = output_dir / "downloads" / re.sub(r"[^A-Za-z0-9_-]", "_", track_id)
        try:
            dl_path, dl_meta = download_external_audio(
                {"url": manual_url, "platform": platform_hint, "match_mode": "manual_url", "score": 1.0},
                dl_dir,
                tags["duration_ms"],
                probe,
            )
        except Exception as exc:
            err_msg = _humanize_download_error(str(exc))
            if "обрыв сети/SSL" in err_msg or is_transient_network_error(str(exc)):
                entry.update(status="network_error", last_error=err_msg)
            else:
                entry.update(status="source_not_found", last_error=f"Ручная ссылка не скачалась: {err_msg}")
            return entry

        from .audio_quality import analyze_audio_quality
        q = analyze_audio_quality(dl_path)
        entry["audio_quality"] = q
        if not manual_entry["skip_quality_check"] and not q.get("acceptable", True):
            preview_path = _save_preview_audio(dl_path, output_dir, track_id)
            shutil.rmtree(dl_dir, ignore_errors=True)
            reasons = ", ".join(q.get("reject_reasons") or []) or "низкое качество звука"
            entry.update(
                status="low_audio_quality",
                preview_file=str(preview_path) if preview_path else "",
                last_error=(
                    f"Аудио по ручной ссылке не прошло проверку качества ({q['quality_score']}/100, {reasons}). "
                    'Можно добавить "skip_quality_check": true в manual-sources.json, если хочешь загрузить эту запись.'
                ),
            )
            return entry
        audio_path = dl_path
        audio_info = dl_meta["audio_info"]
        source_origin = "manual_url"
        source_url = manual_url
        fallback_thumb = dl_meta.get("thumbnail") or ""
        fallback_is_yt = platform_hint == "youtube"
        custom_cover_url = manual_entry.get("cover_url") or ""
        match_mode = "manual_url"
        entry["match_mode"] = match_mode
        entry["match_score"] = 1.0
        entry["match_delta_s"] = round(abs(dl_meta["actual_duration_s"] - tags["duration_ms"] / 1000.0), 2)

    if audio_path is None and allow_external:
        notify(f"[{track_id}] Ищу на SoundCloud, YouTube и Bandcamp: {tags['artist']} - {tags['title']}...")
        search_net_errors: list[str] = []
        candidates = search_external_candidates(source_meta, error_sink=search_net_errors)
        if not candidates and search_net_errors:
            entry.update(
                status="network_error",
                last_error="Временный обрыв сети/SSL при поиске на внешних площадках (повторится автоматически).",
            )
            return entry
        dl_dir = output_dir / "downloads" / re.sub(r"[^A-Za-z0-9_-]", "_", track_id)
        winner_path, dl_meta, compared, err_msg = select_best_external_audio(
            candidates, dl_dir, tags["duration_ms"], probe, notify=notify,
        )
        if compared:
            entry["quality_candidates"] = compared
        if winner_path is None:
            if dl_meta and dl_meta.get("audio_quality"):
                q = dl_meta["audio_quality"]
                entry["audio_quality"] = q
                # Keep a compact preview MP3 so user can listen in Telegram and decide whether to approve it.
                rej = dl_meta.get("rejected_file")
                rej_path = Path(rej) if rej and Path(rej).is_file() else None
                preview_path = _save_preview_audio(rej_path, output_dir, track_id) if rej_path else None
                shutil.rmtree(dl_dir, ignore_errors=True)
                entry.update(
                    status="low_audio_quality",
                    preview_file=str(preview_path) if preview_path else "",
                    last_error=(
                        f"Все найденные копии ({len(compared)}) не прошли проверку качества звука: "
                        f"{err_msg} (лучший результат {q['quality_score']}/100)."
                    ),
                )
            elif err_msg and ("обрыв сети/SSL" in err_msg or is_transient_network_error(err_msg)):
                entry.update(status="network_error", last_error=err_msg)
            else:
                entry.update(
                    status="source_not_found",
                    last_error=err_msg or "Точная версия трека не найдена на SoundCloud, YouTube и Bandcamp.",
                )
            return entry

        audio_path = winner_path
        audio_info = dl_meta["audio_info"]
        source_origin = dl_meta["platform"]
        source_url = dl_meta.get("webpage_url") or dl_meta["url"]
        fallback_thumb = dl_meta.get("thumbnail") or ""
        fallback_is_yt = dl_meta["platform"] == "youtube"
        match_mode = dl_meta.get("match_mode") or "exact"
        entry["match_mode"] = match_mode
        entry["match_score"] = dl_meta.get("score")
        entry["match_delta_s"] = round(abs(dl_meta["actual_duration_s"] - tags["duration_ms"] / 1000.0), 2)
        entry["audio_quality"] = dl_meta["audio_quality"]
        q = dl_meta["audio_quality"]
        mode_note = ", полная unmixed-версия" if match_mode == "unmixed_full_version" else ""
        notify(
            f"[{track_id}] Выбран лучший вариант ({source_origin}, сравнено {q['candidates_compared']}{mode_note}): "
            f"качество {q['quality_score']}/100, срез {q['cutoff_hz'] / 1000:.1f} кГц, "
            f"артефакты {q['artifact_index']:.2f}"
        )

    if audio_path is None:
        entry.update(status="missing_file", last_error="Локальный файл не найден, внешний поиск отключен.")
        return entry

    # 3. Resolve best release artwork (manual cover -> Yandex -> local sidecar -> iTunes/Deezer -> source thumbnail).
    artwork_path = None
    cover_source = ""
    if custom_cover_url:
        try:
            artwork_path = download_image(custom_cover_url, output_dir / "covers", crop_square=False)
            cover_source = "manual_cover"
        except Exception:
            artwork_path = None
    yandex_uri = catalog_cover_uri(probe_matches, tags["album"]) or entry.get("album_cover_uri", "")
    if artwork_path is None and yandex_uri:
        try:
            (output_dir / "covers").mkdir(parents=True, exist_ok=True, mode=0o700)
            artwork_path = save_catalog_cover(yandex_uri, output_dir / "covers")
            cover_source = "yandex_catalog"
        except Exception:
            artwork_path = None
    if artwork_path is None and source_origin == "local_library":
        artwork_path = next(
            (p for suffix in (".jpg", ".jpeg", ".png") if (p := audio_path.with_suffix(suffix)).is_file()),
            None,
        )
        if artwork_path:
            cover_source = "local_sidecar"
    if artwork_path is None:
        artwork_path, cover_source = resolve_artwork(
            source_meta,
            output_dir / "covers",
            yandex_cover_uri="",
            state=state,
            client=client,
            save_yandex_cover=save_catalog_cover,
            fallback_thumbnail=fallback_thumb,
            fallback_is_youtube=fallback_is_yt,
            allow_external=allow_external,
        )
    source_cover = cover_index(audio_info) if audio_info else None
    if artwork_path is None and source_cover is not None:
        cover_source = "embedded_audio"
    if artwork_path is None and source_cover is None:
        entry.update(status="missing_cover", last_error="Не удалось найти обложку исходного релиза.")
        return entry

    # 4. Prepare verified MP3 with exact Yandex tags and cover art.
    mp3_tags = dict(tags)
    mp3_tol = tol_ms
    if match_mode in ("unmixed_full_version", "manual_url") and audio_info:
        actual_ms = int(round(float(audio_info["format"].get("duration") or 0) * 1000))
        if actual_ms > 0:
            mp3_tags["duration_ms"] = actual_ms
            mp3_tol = 4000
    try:
        write_mp3(audio_path, source_cover, artwork_path, mp3_path, mp3_tags, duration_tolerance_ms=mp3_tol)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        entry.update(status="preparation_failed", last_error=str(exc))
        return entry

    entry.update(
        strategy="ugc_upload",
        source_origin=source_origin,
        source_url=source_url,
        cover_source=cover_source,
        cover_file=str(artwork_path) if artwork_path else "",
        prepared_file=str(mp3_path),
        status="ready",
        last_error="",
    )
    return entry


def _check_existing_copy(client: YandexWriteClient, copy_track_id: str) -> str:
    """Return 'valid', 'missing', or 'transient_error' so transient outages never wipe a live copy_track_id."""
    if not copy_track_id:
        return "missing"
    try:
        client.verify_track_playable(copy_track_id)
        return "valid"
    except ApiError as exc:
        if exc.status in (404, 410) or any(
            marker in str(exc) for marker in ("недоступен по метаданным", "в состоянии failed",
                                              "в состоянии error", "в состоянии rejected", "Нет полного аудиопотока")
        ):
            return "missing"
        return "transient_error"


def _verify_existing_copy(client: YandexWriteClient, copy_track_id: str) -> bool:
    return _check_existing_copy(client, copy_track_id) == "valid"


def _ensure_ugc_uploaded(
    client: YandexWriteClient,
    uid: str,
    entry: dict,
    upload_playlist_kind: str,
    ledger: dict,
    output_dir: Path,
    notify=print,
) -> str:
    """Upload the prepared MP3 once into upload_playlist_kind and wait until playable."""
    existing_id = entry.get("copy_track_id") or ""
    if existing_id and _verify_existing_copy(client, existing_id):
        return existing_id

    mp3_path = Path(entry["prepared_file"])
    if not mp3_path.is_file():
        raise ApiError("Подготовленный MP3-файл не найден на диске.")

    filename = _safe_filename(entry["artist"], entry["title"], entry["source_track_id"])
    notify(f"[{entry['source_track_id']}] Загружаю копию '{filename}' в плейлист {uid}:{upload_playlist_kind}...")
    copy_id = ""
    last_upload_exc: ApiError | None = None
    for upload_try in range(2):
        upload_info = client.ugc_upload_url(uid, upload_playlist_kind, filename, visibility="private")
        copy_id = str(upload_info["ugc-track-id"])

        # Record copy_track_id BEFORE uploading binary so crash recovery knows the exact ID.
        entry["copy_track_id"] = copy_id
        entry["copy_album_id"] = ""
        entry["uploaded_to_playlist"] = f"{uid}:{upload_playlist_kind}"
        save_ledger(output_dir, ledger)

        try:
            client.ugc_upload_file(upload_info["post-target"], mp3_path, filename=filename)
            last_upload_exc = None
            break
        except ApiError as exc:
            last_upload_exc = exc
            if upload_try == 0 and exc.status in (None, 429, 500, 502, 503, 504):
                notify(f"[{entry['source_track_id']}] Сервер загрузки Яндекса оборвал прием; запрашиваю новый адрес загрузки...")
                continue
            raise
    if last_upload_exc is not None:
        raise last_upload_exc
    notify(f"[{entry['source_track_id']}] Файл отправлен (copy_id={copy_id}), жду обработку Яндексом...")
    track = client.wait_ugc_playable(copy_id)
    entry["uploaded_at"] = now()

    # Check if Yandex kept exact title and artist from ID3 tags; update only if mismatched.
    actual_title = str(track.get("title") or "").strip()
    actual_artist = str(track.get("ugcArtistName") or ", ".join(
        a.get("name", "") for a in (track.get("artists") or []) if isinstance(a, dict)
    )).strip()
    if actual_title != entry["title"] or actual_artist != entry["artist"]:
        try:
            client.ugc_track_change(copy_id, entry["artist"], entry["title"])
            entry["ugc_metadata_adjusted"] = True
        except ApiError:
            pass

    save_ledger(output_dir, ledger)
    return copy_id


def _apply_owned_playlist(
    client: YandexWriteClient,
    uid: str,
    dest: dict,
    copy_track_id: str,
    copy_album_id: str,
) -> dict:
    cid = str(dest.get("id") or "")
    if ":" not in cid:
        dest.update(status="skipped_unwritable")
        return dest
    owner_uid, kind = cid.split(":", 1)
    if str(owner_uid) != str(uid):
        dest.update(status="skipped_unwritable")
        return dest

    playlist = client.get_playlist(owner_uid, kind)
    tracks = playlist.get("tracks") or []
    cur_idx = _find_in_playlist(playlist, copy_track_id)
    target_positions = dest.get("target_positions") or []
    desired_pos = min(target_positions) if target_positions else (len(tracks) + 1)
    ref = _track_ref(copy_track_id, copy_album_id)

    if cur_idx is None:
        target_idx = max(0, min(desired_pos - 1, len(tracks)))
        client.change_playlist(uid, kind, playlist["revision"], [
            {"op": "insert", "at": target_idx, "tracks": [ref]},
        ])
    else:
        target_idx = max(0, min(desired_pos - 1, max(0, len(tracks) - 1)))
        if cur_idx != target_idx:
            try:
                _move_playlist_track(client, uid, kind, playlist, cur_idx, target_idx, ref)
            except ApiError as exc:
                # Keep track in playlist even if Yandex rejects reordering for this track type.
                dest["position_note"] = f"Трек добавлен, но позиция не изменена: {exc}"

    verified_playlist = client.get_playlist(owner_uid, kind)
    actual_idx = _find_in_playlist(verified_playlist, copy_track_id)
    if actual_idx is None:
        raise ApiError(f"После добавления копия {copy_track_id} не найдена в плейлисте {cid}.")
    dest.update(
        status="done",
        applied_position=actual_idx + 1,
        applied_at=dest.get("applied_at") or now(),
        verified_at=now(),
        error="",
    )
    return dest


def _dir_signature(directory: Path) -> str:
    if not directory.is_dir():
        return ""
    items = sorted(
        f"{p.relative_to(directory)}:{p.stat().st_size}:{int(p.stat().st_mtime)}"
        for p in directory.rglob("*") if p.is_file() and not p.is_symlink()
    )
    return "|".join(items)


def _file_signature(path: Path) -> str:
    if not path.is_file():
        return ""
    st = path.stat()
    return f"{st.st_size}:{int(st.st_mtime)}"


def _save_preview_audio(source_path: Path, output_dir: Path, track_id: str) -> Path | None:
    """Save a compact MP3 preview (<15 MB) of a rejected track so the user can audition it in Telegram."""
    try:
        from .restore import media_tool
        from .platform_utils import hidden_subprocess_kwargs

        previews_dir = Path(output_dir) / "previews"
        previews_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(track_id))
        target = previews_dir / f"{safe_id}.mp3"
        subprocess.run(
            [
                media_tool("ffmpeg"), "-v", "error", "-nostdin", "-y",
                "-i", str(source_path), "-vn", "-c:a", "libmp3lame", "-b:a", "192k",
                str(target),
            ],
            capture_output=True, check=True, timeout=90, **hidden_subprocess_kwargs(),
        )
        if target.is_file() and target.stat().st_size <= 18 * 1024 * 1024:
            return target
        target.unlink(missing_ok=True)
    except Exception:
        pass
    return None


def _cleanup_track_artifacts(output_dir: Path, entry: dict) -> None:
    """Remove temporary downloaded audio, preview, and prepared MP3 once the track is confirmed restored."""
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", entry["source_track_id"])
    dl_dir = Path(output_dir) / "downloads" / safe_id
    if dl_dir.exists():
        shutil.rmtree(dl_dir, ignore_errors=True)
    prepared = entry.get("prepared_file")
    if prepared:
        Path(prepared).unlink(missing_ok=True)
        entry["prepared_file"] = ""
    preview = entry.get("preview_file")
    if preview:
        Path(preview).unlink(missing_ok=True)
        entry["preview_file"] = ""
    entry["cleaned_up_at"] = now()


def _cooldown_active(entry: dict, library_sig: str, cookies_sig: str) -> bool:
    if entry.get("status") not in ("source_not_found", "low_audio_quality"):
        return False
    next_retry = entry.get("next_retry_at")
    if not next_retry:
        return False
    # Break cooldown immediately if user added local files or updated YouTube cookies.
    if entry.get("retry_library_sig", "") != library_sig or entry.get("retry_cookies_sig", "") != cookies_sig:
        return False
    try:
        target = datetime.fromisoformat(next_retry)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) < target
    except ValueError:
        return False


def _set_retry_cooldown(entry: dict, days: int, library_sig: str, cookies_sig: str) -> None:
    if days > 0 and entry.get("status") in ("source_not_found", "low_audio_quality"):
        entry["next_retry_at"] = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        entry["retry_library_sig"] = library_sig
        entry["retry_cookies_sig"] = cookies_sig
    else:
        entry.pop("next_retry_at", None)


def apply_track_restore(
    client: YandexWriteClient,
    uid: str,
    entry: dict,
    ledger: dict,
    output_dir: Path,
    *,
    cleanup_after_restore: bool = True,
    notify=print,
) -> dict:
    """Apply all unfinished destinations for a track with live pre-checks and crash recovery."""
    destinations = entry.get("destinations") or {}
    owned_dests = [d for d in destinations.values() if d.get("kind") == "owned_playlist"]
    likes_dest = destinations.get("likes")
    strategy = entry.get("strategy")

    # 1. Ensure copy_track_id exists and is playable (upload ONCE if UGC).
    copy_id = entry.get("copy_track_id") or ""
    copy_album_id = entry.get("copy_album_id") or ""

    if strategy == "ugc_upload":
        copy_state = _check_existing_copy(client, copy_id)
        if copy_state == "transient_error":
            raise ApiError(f"Временная ошибка проверки ранее загруженной копии {copy_id}. Повтор позже.")
        if copy_state != "valid":
            # Pick target playlist for upload: first existing owned playlist, or a temporary private playlist.
            upload_kind = None
            for dest in owned_dests:
                cand_kind = dest["id"].split(":", 1)[1]
                try:
                    client.get_playlist(uid, cand_kind)
                    upload_kind = cand_kind
                    break
                except ApiError as exc:
                    if exc.status == 404:
                        dest.update(status="playlist_deleted", error="Плейлист был удален в аккаунте.")
                        save_ledger(output_dir, ledger)
                        continue
                    raise
            if not upload_kind and likes_dest:
                temp_kind = entry.get("temp_playlist_kind")
                if temp_kind:
                    try:
                        client.get_playlist(uid, str(temp_kind))
                        upload_kind = str(temp_kind)
                    except ApiError:
                        temp_kind = None
                if not upload_kind:
                    temp_pl = client.create_playlist(uid, "Восстановление (временный)", visibility="private")
                    upload_kind = str(temp_pl["kind"])
                    entry["temp_playlist_kind"] = upload_kind
                    entry["temp_playlist_deleted"] = False
                    save_ledger(output_dir, ledger)
            if not upload_kind:
                entry.update(status="no_writable_destinations", last_error="Нет доступных для записи плейлистов или лайков.")
                save_ledger(output_dir, ledger)
                return entry
            copy_id = _ensure_ugc_uploaded(client, uid, entry, upload_kind, ledger, output_dir, notify=notify)
    elif strategy == "yandex_catalog":
        if _check_existing_copy(client, copy_id) != "valid":
            raise ApiError(f"Выбранный каталожный дубликат {copy_id} недоступен.")
    else:
        return entry

    # 2. Apply owned playlists (re-check live state before writing).
    any_failed = False
    for dest in owned_dests:
        if dest.get("status") == "playlist_deleted":
            continue
        if dest.get("status") == "done" and dest.get("verified_at"):
            continue
        try:
            _apply_owned_playlist(client, uid, dest, copy_id, copy_album_id)
            notify(f"[{entry['source_track_id']}] Плейлист «{dest['title']}»: добавлен на позицию {dest['applied_position']}.")
        except ApiError as exc:
            if exc.status == 404:
                dest.update(status="playlist_deleted", error="Плейлист был удален в аккаунте.")
            else:
                any_failed = True
                dest.update(status="failed", error=str(exc))
                entry["last_error"] = str(exc)
        save_ledger(output_dir, ledger)

    # 3. Apply «Мне нравится» (check live likes first).
    if likes_dest and likes_dest.get("status") != "done":
        try:
            likes = client.get_likes(uid)
            if not _in_likes(likes, copy_id):
                client.like_tracks(uid, [_like_ref(copy_id, copy_album_id)])
                likes = client.get_likes(uid)
            if not _in_likes(likes, copy_id):
                raise ApiError(f"Копия {copy_id} не появилась в «Мне нравится» после лайка.")
            likes_dest.update(status="done", applied_at=likes_dest.get("applied_at") or now(), verified_at=now(), error="")
            notify(f"[{entry['source_track_id']}] Поставлен лайк копии {copy_id}.")
        except ApiError as exc:
            any_failed = True
            likes_dest.update(status="failed", error=str(exc))
            entry["last_error"] = str(exc)
        save_ledger(output_dir, ledger)

    # 4. If temporary private playlist was used (likes-only UGC flow), delete it ONLY after like is confirmed,
    #    then verify the track remains in «Мне нравится» AND is playable!
    temp_kind = entry.get("temp_playlist_kind")
    if temp_kind and not entry.get("temp_playlist_deleted"):
        if likes_dest and likes_dest.get("status") == "done":
            try:
                client.delete_playlist(uid, str(temp_kind))
                entry["temp_playlist_deleted"] = True
                entry["temp_playlist_deleted_at"] = now()
                save_ledger(output_dir, ledger)

                likes_after = client.get_likes(uid)
                if not _in_likes(likes_after, copy_id):
                    raise ApiError("После удаления временного плейлиста трек исчез из «Мне нравится».")
                playback = client.verify_track_playable(copy_id)
                entry["playback_verified"] = True
                entry["playback_verified_at"] = now()
                entry["playback_bitrate_kbps"] = playback.get("best_bitrate_kbps")
                notify(f"[{entry['source_track_id']}] Временный плейлист удален; трек доступен и воспроизводится из «Мне нравится».")
            except ApiError as exc:
                any_failed = True
                entry["last_error"] = str(exc)
            save_ledger(output_dir, ledger)
        else:
            any_failed = True

    # 5. Final playback verification for all strategies.
    if not entry.get("playback_verified") and not any_failed:
        try:
            playback = client.verify_track_playable(copy_id)
            entry["playback_verified"] = True
            entry["playback_verified_at"] = now()
            entry["playback_bitrate_kbps"] = playback.get("best_bitrate_kbps")
        except ApiError as exc:
            any_failed = True
            entry["last_error"] = str(exc)

    writable = [
        d for d in destinations.values()
        if d.get("kind") in ("owned_playlist", "likes") and d.get("status") != "playlist_deleted"
    ]
    if not writable:
        entry["status"] = "no_writable_destinations"
        entry["last_error"] = "Нет доступных для записи плейлистов или лайков."
        save_ledger(output_dir, ledger)
        return entry
    all_done = all(d.get("status") == "done" for d in writable)
    temp_ok = not temp_kind or bool(entry.get("temp_playlist_deleted"))
    if all_done and temp_ok and entry.get("playback_verified") and not any_failed:
        entry["status"] = "restored"
        entry["restored_at"] = entry.get("restored_at") or now()
        entry["last_error"] = ""
        entry.pop("next_retry_at", None)
        if cleanup_after_restore:
            _cleanup_track_artifacts(output_dir, entry)
    elif any(d.get("status") == "done" for d in writable):
        entry["status"] = "partial"
    else:
        entry["status"] = "failed"
    save_ledger(output_dir, ledger)
    return entry


def build_track_entry(state: dict, track_id: str, event: dict, existing: dict | None = None) -> dict:
    from .restore import title_for

    track = state["tracks"][track_id]
    meta = track.get("metadata") or {}
    fresh_dests = _destinations_from_event(state, event)
    entry = dict(existing or {})
    entry.update(
        source_track_id=track_id,
        lost_at=event["at"],
        raw_title=meta.get("title", ""),
        version=meta.get("version", ""),
        title=title_for(meta),
        artists=list(meta.get("artists") or []),
        artist=", ".join(meta.get("artists") or []),
        album=meta.get("album", ""),
        year=meta.get("year", ""),
        duration_ms=meta.get("duration_ms"),
        isrc=meta.get("isrc", ""),
        album_cover_uri=meta.get("album_cover_uri", "") or entry.get("album_cover_uri", ""),
        destinations=_merge_destinations(entry.get("destinations") or {}, fresh_dests),
    )
    entry.setdefault("status", "pending")
    return entry


_RU_TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z",
    "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p",
    "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts", "ч": "ch",
    "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})


def _translit_norm(value: str) -> str:
    from .matching import normalize
    return normalize(value).translate(_RU_TRANSLIT)


def _strip_all_brackets(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\([^)]*\)|\[[^]]*\]", " ", str(value or ""))).strip()


def _phrase_in_text(phrase: str, haystack: str) -> bool:
    if not phrase or len(phrase) < 4 or not haystack:
        return False
    return bool(re.search(r"(?:^|\s)" + re.escape(phrase) + r"(?:$|\s)", haystack))


def find_present_library_copy(state: dict, meta: dict, *, exclude_track_id: str = "") -> tuple[str, dict] | None:
    """Detect whether the user already has an available copy (manual UGC upload or catalog duplicate) in their library."""
    from .matching import normalize, similarity
    from .sources import artist_match_score, clean_title_core, ext_version_flags, numbers_in, split_artists_list

    src_title = str(meta.get("title") or "")
    src_ver = str(meta.get("version") or "")
    src_album = str(meta.get("album") or "")
    src_artists = split_artists_list(meta.get("artists") or meta.get("artist") or [])
    src_dur = meta.get("duration_ms") or 0
    src_isrc = normalize(meta.get("isrc") or "")
    if not src_title or not src_artists:
        return None

    src_core = clean_title_core(src_title, src_ver, album=src_album)
    src_base = normalize(_strip_all_brackets(src_title)) or src_core
    src_base_tr = _translit_norm(_strip_all_brackets(src_title)) or _translit_norm(src_core)
    src_nums = numbers_in(src_base)
    src_flags = ext_version_flags(src_title, src_ver, album=src_album)
    src_artists_norm = [normalize(a) for a in src_artists if normalize(a)]
    src_artists_tr = [_translit_norm(a) for a in src_artists if _translit_norm(a)]
    excl = base_id(exclude_track_id) if exclude_track_id else ""

    for ptid, prec in (state.get("tracks") or {}).items():
        if prec.get("status") != "present":
            continue
        if excl and base_id(ptid) == excl:
            continue
        pm = prec.get("metadata") or {}
        p_is_upload = bool(pm.get("is_upload") or pm.get("filename"))
        p_title = str(pm.get("title") or "")
        p_ver = str(pm.get("version") or "")
        p_fn = str(pm.get("filename") or "")
        p_album = str(pm.get("album") or "")
        p_artists = split_artists_list(pm.get("artists") or [])
        p_dur = pm.get("duration_ms") or 0
        p_isrc = normalize(pm.get("isrc") or "")

        if p_is_upload:
            # Manual user upload: allow transliterated filenames, truncated tags, or single co-artist credit.
            p_blob_norm = normalize(" ".join([p_title, p_fn, *p_artists]))
            p_blob_tr = _translit_norm(" ".join([p_title, p_fn, *p_artists]))
            artist_ok = (
                (bool(p_artists) and artist_match_score(src_artists, p_artists) >= 0.85)
                or any(len(a) >= 3 and _phrase_in_text(a, p_blob_norm) for a in src_artists_norm)
                or any(len(a) >= 3 and _phrase_in_text(a, p_blob_tr) for a in src_artists_tr)
            )
            if not artist_ok:
                continue
            p_base = normalize(_strip_all_brackets(p_title or p_fn))
            p_base_tr = _translit_norm(_strip_all_brackets(p_title or p_fn))
            p_fn_tr = _translit_norm(p_fn)
            title_ok = (
                (src_nums == numbers_in(p_base) and similarity(src_base, p_base) >= 0.85)
                or (src_nums == numbers_in(p_base_tr) and similarity(src_base_tr, p_base_tr) >= 0.85)
                or _phrase_in_text(src_base, p_blob_norm)
                or _phrase_in_text(src_base_tr, p_fn_tr)
            )
            if not title_ok:
                continue
            # Reject if user's upload introduces an incompatible version (e.g. slowed/instrumental when source wasn't).
            p_flags = ext_version_flags(p_title, p_ver, album=p_album)
            extra_flags = p_flags - src_flags - {"mixed"}
            if extra_flags:
                continue
            if src_dur and p_dur and abs(p_dur - src_dur) > max(15000, src_dur * 0.15):
                continue
            return str(ptid), prec
        else:
            # Official catalog track in user's library: require strict exact-version & primary-artist match.
            if src_isrc and p_isrc:
                if src_isrc == p_isrc and (not src_dur or not p_dur or abs(p_dur - src_dur) <= 5000):
                    return str(ptid), prec
                continue
            p_core = clean_title_core(p_title, p_ver, album=p_album)
            if not p_core or src_nums != numbers_in(p_core):
                continue
            if similarity(src_core, p_core) < 0.92:
                continue
            p_flags = ext_version_flags(p_title, p_ver, album=p_album)
            if src_flags != p_flags:
                continue
            if not p_artists:
                continue
            primary_ok = similarity(src_artists[0], p_artists[0]) >= 0.85 or any(
                similarity(src_artists[0], pa) >= 0.90 for pa in p_artists
            )
            if not primary_ok or artist_match_score(src_artists, p_artists) < 0.85:
                continue
            if src_dur and p_dur and abs(p_dur - src_dur) > 5000:
                continue
            return str(ptid), prec
    return None


def list_existing_unavailable(state: dict, *, ledger: dict | None = None, include_duplicates: bool = False) -> list[dict]:
    """Return currently unavailable tracks from before monitoring started, excluding already-present manual copies."""
    tracked_losses = {
        str(ev.get("track_id"))
        for ev in (state.get("events") or [])
        if ev.get("kind") == "platform_unavailable"
    }
    ledger_tracks = (ledger or {}).get("tracks") or {}
    items = []
    for tid, track in (state.get("tracks") or {}).items():
        tid_s = str(tid)
        if tid_s in tracked_losses:
            continue
        if track.get("status") != "unavailable":
            continue
        led_item = ledger_tracks.get(tid_s) or {}
        if led_item.get("status") in ("restored", "ignored"):
            continue
        meta = track.get("metadata") or {}
        if not include_duplicates and find_present_library_copy(state, meta, exclude_track_id=tid_s):
            continue
        memberships = track.get("memberships") or track.get("historical_memberships") or {}
        items.append({
            "track_id": tid_s,
            "title": meta.get("title") or meta.get("filename") or tid_s,
            "version": meta.get("version") or "",
            "artists": list(meta.get("artists") or []),
            "artist": ", ".join(meta.get("artists") or []),
            "album": meta.get("album") or "",
            "duration_ms": meta.get("duration_ms"),
            "memberships": {cid: m.get("title") or cid for cid, m in memberships.items()},
        })
    return items


def _synthetic_loss_event(state: dict, track_id: str) -> dict | None:
    track = (state.get("tracks") or {}).get(track_id)
    if not track or track.get("status") != "unavailable":
        return None
    memberships = copy.deepcopy(track.get("memberships") or track.get("historical_memberships") or {})
    if not memberships:
        return None
    return {
        "at": track.get("first_unavailable") or state.get("updated_at") or now(),
        "track_id": track_id,
        "kind": "platform_unavailable",
        "previous_memberships": memberships,
        "synthetic_existing_unavailable": True,
    }


def _latest_loss_events(
    state: dict,
    *,
    include_existing_unavailable: bool = False,
    only_track_id: str | None = None,
) -> dict[str, dict]:
    """Merge memberships across repeated loss events, with opt-in support for pre-existing gray tracks."""
    losses: dict[str, dict] = {}
    for event in state.get("events", []):
        if event.get("kind") != "platform_unavailable":
            continue
        tid = event["track_id"]
        prev = losses.get(tid)
        if prev is None:
            losses[tid] = {**event, "previous_memberships": dict(event.get("previous_memberships") or {})}
        else:
            merged_members = dict(prev.get("previous_memberships") or {})
            merged_members.update(event.get("previous_memberships") or {})
            losses[tid] = {**event, "previous_memberships": merged_members}

    if include_existing_unavailable:
        for tid, track in (state.get("tracks") or {}).items():
            if tid not in losses:
                if find_present_library_copy(state, track.get("metadata") or {}, exclude_track_id=str(tid)):
                    continue
                synth = _synthetic_loss_event(state, tid)
                if synth is not None:
                    losses[tid] = synth
    elif only_track_id and only_track_id not in losses:
        synth = _synthetic_loss_event(state, only_track_id)
        if synth is not None:
            losses[only_track_id] = synth
    return losses


def _hours_since(iso_ts: str | None) -> float:
    if not iso_ts:
        return 1e9
    try:
        dt = datetime.fromisoformat(iso_ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
    except ValueError:
        return 1e9


def _find_official_yandex_for_upgrade(client: YandexWriteClient, entry: dict) -> tuple[str, str] | None:
    """Return (official_track_id, album_id) ONLY if an official playable Yandex catalog track exists."""
    from .matching import similarity

    source_id = entry["source_track_id"]
    probe_matches: list[dict] = []
    try:
        availability, probe_matches = probe_track(client.read_api, source_id)
    except ApiError:
        availability = "unknown"

    if availability == "available":
        try:
            playback = client.verify_track_playable(source_id)
            track = playback.get("track") or {}
            if not is_upload(track):
                albums = [a for a in (track.get("albums") or []) if isinstance(a, dict) and a.get("id")]
                best_album_id = ""
                if albums:
                    best_album_id = str(albums[0]["id"])
                    target_album = entry.get("album") or ""
                    if target_album:
                        best_sc = -1.0
                        for alb in albums:
                            sc = similarity(target_album, alb.get("title", ""))
                            if sc > best_sc:
                                best_sc = sc
                                best_album_id = str(alb["id"])
                return base_id(source_id), best_album_id
        except ApiError:
            pass

    source_meta = {
        "track_id": source_id,
        "title": entry.get("raw_title") or entry.get("title", ""),
        "version": entry.get("version", ""),
        "artists": entry.get("artists") or [entry.get("artist", "")],
        "album": entry.get("album", ""),
        "duration_ms": entry.get("duration_ms"),
        "isrc": entry.get("isrc", ""),
    }
    replacement = find_yandex_replacement(
        client, source_meta, probe_matches=probe_matches, allow_unmixed=False,
    )
    if replacement:
        return base_id(replacement["track_id"]), str(replacement.get("album_id") or "")
    return None


def upgrade_ugc_to_yandex_official(
    client: YandexWriteClient,
    uid: str,
    entry: dict,
    ledger: dict,
    output_dir: Path,
    *,
    min_check_hours: float = 24.0,
    force_check: bool = False,
    notify=print,
) -> bool:
    """Replace an uploaded UGC copy with the official Yandex Music track when it returns to catalog."""
    if entry.get("status") != "restored" or entry.get("strategy") != "ugc_upload":
        return False
    old_ugc_id = entry.get("copy_track_id") or ""
    if not old_ugc_id:
        return False
    if not force_check and _hours_since(entry.get("last_catalog_upgrade_check_at")) < min_check_hours:
        return False

    entry["last_catalog_upgrade_check_at"] = now()
    official = _find_official_yandex_for_upgrade(client, entry)
    if not official:
        save_ledger(output_dir, ledger)
        return False

    official_id, official_album_id = official
    ref = _track_ref(official_id, official_album_id)
    destinations = entry.get("destinations") or {}
    any_failed = False

    # 1. Swap UGC copy for official Yandex track in each owned playlist (never delete the gray original row).
    for dest in destinations.values():
        if dest.get("kind") != "owned_playlist" or dest.get("status") != "done":
            continue
        cid = str(dest.get("id") or "")
        if ":" not in cid:
            continue
        owner_uid, kind = cid.split(":", 1)
        if str(owner_uid) != str(uid):
            continue
        try:
            pl = client.get_playlist(owner_uid, kind)
            old_idx = _find_in_playlist(pl, old_ugc_id)
            off_idx = _find_in_playlist(pl, official_id)
            if off_idx is not None and old_idx is not None and base_id(old_ugc_id) != base_id(official_id):
                client.change_playlist(uid, kind, pl["revision"], [
                    {"op": "delete", "from": old_idx, "to": old_idx + 1},
                ])
                pl_after = client.get_playlist(owner_uid, kind)
                verified_idx = _find_in_playlist(pl_after, official_id)
                if verified_idx is None:
                    raise ApiError(f"Официальный трек {official_id} не найден в плейлисте {cid} после замены.")
                dest["applied_position"] = verified_idx + 1
                dest["verified_at"] = now()
            elif off_idx is None and old_idx is not None:
                client.change_playlist(uid, kind, pl["revision"], [
                    {"op": "delete", "from": old_idx, "to": old_idx + 1},
                    {"op": "insert", "at": old_idx, "tracks": [ref]},
                ])
                pl_after = client.get_playlist(owner_uid, kind)
                verified_idx = _find_in_playlist(pl_after, official_id)
                if verified_idx is None:
                    raise ApiError(f"Официальный трек {official_id} не найден в плейлисте {cid} после замены.")
                dest["applied_position"] = verified_idx + 1
                dest["verified_at"] = now()
            elif off_idx is not None:
                dest["applied_position"] = off_idx + 1
                dest["verified_at"] = now()
        except ApiError as exc:
            if exc.status == 404:
                dest.update(status="playlist_deleted", error="Плейлист был удален в аккаунте.")
            else:
                any_failed = True
                entry["last_upgrade_error"] = str(exc)
        save_ledger(output_dir, ledger)

    # 2. Swap in «Мне нравится»: add official track and confirm before unliking old UGC copy.
    likes_dest = destinations.get("likes")
    if likes_dest and likes_dest.get("status") == "done":
        try:
            likes = client.get_likes(uid)
            if not _in_likes(likes, official_id):
                client.like_tracks(uid, [_like_ref(official_id, official_album_id)])
                likes = client.get_likes(uid)
            if not _in_likes(likes, official_id):
                raise ApiError(f"Официальный трек {official_id} не появился в «Мне нравится».")
            if base_id(old_ugc_id) != base_id(official_id) and _in_likes(likes, old_ugc_id):
                client.unlike_tracks(uid, [old_ugc_id])
            likes_dest["verified_at"] = now()
        except ApiError as exc:
            any_failed = True
            entry["last_upgrade_error"] = str(exc)
        save_ledger(output_dir, ledger)

    if any_failed:
        return False

    entry.update(
        upgraded_from_ugc_id=old_ugc_id,
        upgraded_to_yandex_at=now(),
        strategy="yandex_catalog",
        source_origin="yandex_catalog",
        source_url=f"https://music.yandex.ru/track/{official_id}",
        copy_track_id=official_id,
        copy_album_id=official_album_id,
        last_error="",
    )
    entry.pop("last_upgrade_error", None)
    notify(
        f"[{entry['source_track_id']}] Оригинал появился в Яндексе (ID {official_id}): "
        f"UGC-копия {old_ugc_id} заменена на официальный трек."
    )
    save_ledger(output_dir, ledger)
    return True


def run_restore_pipeline(
    state: dict,
    library_dir: Path,
    output_dir: Path,
    client: YandexWriteClient,
    *,
    apply_writes: bool = False,
    allow_external: bool = True,
    only_track_id: str | None = None,
    force_retry: bool = False,
    retry_not_found_days: int = 3,
    cleanup_after_restore: bool = True,
    upgrade_ugc_to_yandex_catalog: bool = True,
    include_existing_unavailable: bool = False,
    notify=print,
) -> dict:
    """Full daily pipeline: verify each missing ID -> find/prepare copy -> optionally apply to real playlists."""
    from .__main__ import locked

    output_dir = Path(output_dir).resolve()
    library_dir = Path(library_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    library_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    library_sig = _dir_signature(library_dir)
    browser_cfg = str(load_restore_config().get("youtube_cookies_browser") or "").strip().lower()
    cookies_sig = f"{_file_signature(YOUTUBE_COOKIES_FILE)}|browser:{browser_cfg}"

    uid = client.account_uid()
    if str(uid) != str(state["account_uid"]):
        raise ApiError("Аккаунт Яндекса отличается от аккаунта каталога.")

    upgraded_ids: list[str] = []
    with locked(output_dir):
        ledger = load_ledger(output_dir, uid)
        losses = _latest_loss_events(
            state,
            include_existing_unavailable=include_existing_unavailable,
            only_track_id=only_track_id,
        )
        for track_id, event in losses.items():
            if only_track_id and track_id != only_track_id:
                continue
            track = state["tracks"].get(track_id)
            if not track or track.get("status") != "unavailable":
                existing_entry = ledger["tracks"].get(track_id)
                if existing_entry and track and track.get("status") == "present":
                    if (
                        apply_writes
                        and upgrade_ugc_to_yandex_catalog
                        and existing_entry.get("status") == "restored"
                        and existing_entry.get("strategy") == "ugc_upload"
                    ):
                        if upgrade_ugc_to_yandex_official(
                            client, uid, existing_entry, ledger, output_dir,
                            force_check=True, notify=notify,
                        ):
                            upgraded_ids.append(track_id)
                    elif existing_entry.get("status") != "restored":
                        existing_entry["status"] = "available_again"
                        existing_entry["availability"] = "available"
                        existing_entry["availability_checked_at"] = now()
                        save_ledger(output_dir, ledger)
                continue

            entry = build_track_entry(state, track_id, event, ledger["tracks"].get(track_id))
            ledger["tracks"][track_id] = entry

            # Skip tracks explicitly ignored by the user unless they manually targeted this track_id.
            if entry.get("status") == "ignored" and not only_track_id:
                continue

            # If the user already restored this track manually in their library (available copy exists),
            # avoid creating a duplicate copy!
            if not only_track_id and not entry.get("copy_track_id"):
                existing_copy = find_present_library_copy(state, track.get("metadata") or {}, exclude_track_id=track_id)
                if existing_copy is not None:
                    present_id, present_rec = existing_copy
                    present_members = set((present_rec.get("memberships") or {}).keys())
                    needed_members = {
                        cid for cid, d in (entry.get("destinations") or {}).items()
                        if d.get("kind") in ("likes", "owned_playlist")
                    }
                    if not needed_members or needed_members.issubset(present_members):
                        entry.update(
                            status="restored",
                            strategy="manual_existing",
                            source_origin="local_library",
                            copy_track_id=present_id,
                            playback_verified=True,
                            restored_at=entry.get("restored_at") or now(),
                            last_error="",
                        )
                        for cid, d in (entry.get("destinations") or {}).items():
                            if cid in present_members:
                                d["status"] = "done"
                        save_ledger(output_dir, ledger)
                        continue

            # If already completely restored and verified, ensure temporary files are cleaned and check official upgrade.
            if entry.get("status") == "restored" and entry.get("playback_verified"):
                if cleanup_after_restore and not entry.get("cleaned_up_at"):
                    _cleanup_track_artifacts(output_dir, entry)
                    save_ledger(output_dir, ledger)
                if apply_writes and upgrade_ugc_to_yandex_catalog and entry.get("strategy") == "ugc_upload":
                    if upgrade_ugc_to_yandex_official(
                        client, uid, entry, ledger, output_dir,
                        force_check=force_retry, notify=notify,
                    ):
                        upgraded_ids.append(track_id)
                continue

            # Respect cooldown for previously unfound / low-quality tracks unless local files or cookies changed.
            if not force_retry and _cooldown_active(entry, library_sig, cookies_sig):
                continue

            # Re-verify source track ID before restoring.
            try:
                availability, probe_matches = probe_track(client.read_api, track_id)
            except ApiError as exc:
                availability, probe_matches = "unknown", []
                entry["last_error"] = str(exc)

            entry["availability"] = availability
            entry["availability_checked_at"] = now()
            if availability == "available":
                entry["status"] = "available_again"
                entry.pop("next_retry_at", None)
                save_ledger(output_dir, ledger)
                continue
            if availability != "unavailable":
                entry["status"] = "availability_unconfirmed"
                if not entry.get("last_error"):
                    entry["last_error"] = "Одиночный и пакетный ответы API Яндекса противоречат друг другу; восстановление отложено."
                save_ledger(output_dir, ledger)
                continue

            # If copy_track_id was already recorded from a previous interrupted run, check it carefully!
            existing_copy_id = entry.get("copy_track_id") or ""
            copy_state = _check_existing_copy(client, existing_copy_id)
            if copy_state == "transient_error":
                entry.update(status="partial" if any(
                    d.get("status") == "done" for d in (entry.get("destinations") or {}).values()
                ) else "failed", last_error=f"Временная ошибка проверки копии {existing_copy_id}; отложено до следующего запуска.")
                save_ledger(output_dir, ledger)
                continue
            if copy_state == "valid":
                # Resume unfinished destinations even if a previous run temporarily set availability_unconfirmed.
                if entry.get("status") not in ("restored", "partial", "copy_ready", "ready"):
                    has_done = any(d.get("status") == "done" for d in (entry.get("destinations") or {}).values())
                    entry["status"] = "partial" if has_done else "copy_ready"
                    save_ledger(output_dir, ledger)
            else:
                has_done = any(d.get("status") == "done" for d in (entry.get("destinations") or {}).values())
                if existing_copy_id and not has_done:
                    entry["copy_track_id"] = ""
                    entry["copy_album_id"] = ""
                if not existing_copy_id or not has_done:
                    acquire_copy_source(
                        client,
                        state,
                        entry,
                        probe_matches,
                        library_dir,
                        output_dir,
                        allow_external=allow_external,
                        notify=notify,
                    )
                    _set_retry_cooldown(entry, retry_not_found_days, library_sig, cookies_sig)
                    save_ledger(output_dir, ledger)

            if apply_writes and entry.get("status") in ("ready", "copy_ready", "partial", "failed"):
                if entry.get("strategy") in ("ugc_upload", "yandex_catalog"):
                    try:
                        apply_track_restore(
                            client, uid, entry, ledger, output_dir,
                            cleanup_after_restore=cleanup_after_restore, notify=notify,
                        )
                    except ApiError as exc:
                        entry.update(status="failed", last_error=str(exc))
                        save_ledger(output_dir, ledger)

        save_ledger(output_dir, ledger)

        # Also write queue.json summary for compatibility and quick inspection.
        items_list = list(ledger["tracks"].values())
        report = {
            "catalog_updated_at": state["updated_at"],
            "library": str(library_dir),
            "apply_writes": apply_writes,
            "upgraded": upgraded_ids,
            "counts": dict(Counter(item.get("status", "unknown") for item in items_list)),
            "items": items_list,
        }
        dump_json(output_dir / "queue.json", report)
        return report


def run_test_playlist(
    state: dict,
    library_dir: Path,
    output_dir: Path,
    client: YandexWriteClient,
    *,
    track_id: str | None = None,
    playlist_title: str = "Тест восстановления треков",
    notify=print,
) -> dict:
    """Run the complete pipeline for ONE missing track into a private test playlist and leave it for user review."""
    from .__main__ import locked

    output_dir = Path(output_dir).resolve()
    library_dir = Path(library_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    library_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    uid = client.account_uid()
    if str(uid) != str(state["account_uid"]):
        raise ApiError("Аккаунт Яндекса отличается от аккаунта каталога.")

    with locked(output_dir):
        ledger = load_ledger(output_dir, uid)
        losses = _latest_loss_events(state, only_track_id=track_id)
        candidates = [tid for tid, ev in losses.items()
                      if state["tracks"].get(tid, {}).get("status") == "unavailable"]
        if track_id:
            if track_id not in losses:
                raise ApiError(f"Трек {track_id} отсутствует в списке пропавших.")
            candidates = [track_id]
        if not candidates:
            raise ApiError("В списке пропавших сейчас нет недоступных треков.")

        chosen_entry = None
        probe_matches = []
        for tid in candidates:
            availability, matches_list = probe_track(client.read_api, tid)
            if availability != "unavailable":
                notify(f"[{tid}] Пропущен для теста: availability={availability}")
                continue
            entry = build_track_entry(state, tid, losses[tid], ledger["tracks"].get(tid))
            entry["availability"] = availability
            entry["availability_checked_at"] = now()
            acquire_copy_source(client, state, entry, matches_list, library_dir, output_dir,
                                allow_external=True, notify=notify)
            if entry.get("status") in ("ready", "copy_ready"):
                chosen_entry = entry
                probe_matches = matches_list
                break
            notify(f"[{tid}] Не удалось подготовить ({entry.get('status')}): {entry.get('last_error')}")

        if chosen_entry is None:
            raise ApiError("Не удалось найти и подготовить ни один трек из списка пропавших.")

        # Create private test playlist (left intact for the user to inspect!).
        test_pl = client.create_playlist(uid, playlist_title, visibility="private")
        kind = str(test_pl["kind"])
        cid = f"{uid}:{kind}"
        notify(f"Создан приватный тестовый плейлист «{playlist_title}» ({cid}).")

        test_record = dict(chosen_entry)
        test_record["test_playlist_id"] = cid
        test_record["test_playlist_kind"] = kind
        test_record["test_playlist_title"] = playlist_title
        test_record["test_playlist_url"] = f"https://music.yandex.ru/users/{uid}/playlists/{kind}"
        ledger["test_runs"][chosen_entry["source_track_id"]] = test_record
        ledger["tracks"][chosen_entry["source_track_id"]] = chosen_entry
        save_ledger(output_dir, ledger)

        if test_record["strategy"] == "ugc_upload":
            copy_id = _ensure_ugc_uploaded(client, uid, test_record, kind, ledger, output_dir, notify=notify)
        else:
            copy_id = test_record["copy_track_id"]
            pl = client.get_playlist(uid, kind)
            client.change_playlist(uid, kind, pl["revision"], [
                {"op": "insert", "at": 0, "tracks": [_track_ref(copy_id, test_record.get("copy_album_id", ""))]},
            ])

        verified_pl = client.get_playlist(uid, kind)
        idx = _find_in_playlist(verified_pl, copy_id)
        if idx is None:
            raise ApiError(f"Копия {copy_id} не найдена в тестовом плейлисте {cid}.")
        playback = client.verify_track_playable(copy_id)
        track_live = playback["track"]

        test_record.update(
            copy_track_id=copy_id,
            test_position=idx + 1,
            playback_verified=True,
            playback_verified_at=now(),
            playback_bitrate_kbps=playback.get("best_bitrate_kbps"),
            live_title=track_live.get("title"),
            live_artist=track_live.get("ugcArtistName") or ", ".join(
                a.get("name", "") for a in (track_live.get("artists") or []) if isinstance(a, dict)
            ),
            live_album=(track_live.get("metaData") or {}).get("album") or (
                (track_live.get("albums") or [{}])[0].get("title") if track_live.get("albums") else ""
            ),
            live_cover_uri=track_live.get("coverUri") or "",
            live_duration_ms=track_live.get("durationMs"),
            tested_at=now(),
        )
        ledger["test_runs"][chosen_entry["source_track_id"]] = test_record
        # Keep real-playlist destinations untouched (pending) in ledger["tracks"] until user confirms!
        ledger["tracks"][chosen_entry["source_track_id"]] = chosen_entry
        save_ledger(output_dir, ledger)
        return test_record
