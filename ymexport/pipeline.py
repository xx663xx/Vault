"""Automated idempotent restoration pipeline with crash recovery ledger."""
from __future__ import annotations

import copy
import json
import logging
import re
import shutil
import subprocess
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock

from .archive import now
from .artwork import download_image, enrich_missing_metadata, prepare_local_cover, resolve_artwork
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
from .storage import (
    blocking_file_lock,
    invalidate_json_cache,
    read_json,
    read_json_cached,
    update_json_locked,
)
from .transport import ApiError, dump_json
from .yandex_write import YandexWriteClient

logger = logging.getLogger("ymexport.pipeline")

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
    "telegram_notify_level": "all",
    "telegram_chat_id": "",
}


def load_manual_sources(library_dir: Path) -> dict[str, dict]:
    """Read optional manual-sources.json from data/manual-files (URLs or explicit local audio files)."""
    path = Path(library_dir) / "manual-sources.json"
    if not path.is_file():
        return {}
    raw = read_json(path)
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
                parsed[tid] = {"url": url, "file": "", "cover_url": "", "cover_file": "", "skip_quality_check": False}
        elif isinstance(value, dict):
            url = str(value.get("url") or "").strip()
            file_ref = str(value.get("file") or "").strip()
            cover_url = str(value.get("cover_url") or "").strip()
            cover_file = str(value.get("cover_file") or "").strip()
            if url.startswith(("https://", "http://")) or file_ref or cover_url or cover_file:
                parsed[tid] = {
                    "url": url if url.startswith(("https://", "http://")) else "",
                    "file": file_ref,
                    "cover_url": cover_url,
                    "cover_file": cover_file,
                    "skip_quality_check": bool(value.get("skip_quality_check", False)),
                }
    return parsed


def remove_manual_source(track_id: str, library_dir: Path) -> bool:
    """Remove a consumed manual source entry from manual-sources.json under a file lock."""
    path = Path(library_dir) / "manual-sources.json"
    if not path.is_file():
        return False
    tid = base_id(str(track_id).strip())
    removed = False

    def _mutate(data: dict) -> dict:
        nonlocal removed
        for key in list(data.keys()):
            if isinstance(key, str) and not key.startswith("_") and base_id(key.strip()) == tid:
                data.pop(key, None)
                removed = True
        return data

    try:
        update_json_locked(path, _mutate)
    except Exception as exc:
        logger.warning("Не удалось очистить запись %s из manual-sources.json: %s", tid, exc)
    return removed


def load_restore_config(path: Path = CONFIG_PATH) -> dict:
    data = read_json_cached(path)
    if data:
        return {**DEFAULT_CONFIG, **data}
    return dict(DEFAULT_CONFIG)


def save_restore_config(config: dict, path: Path = CONFIG_PATH) -> dict:
    merged = {**DEFAULT_CONFIG, **config}
    dump_json(path, merged)
    invalidate_json_cache(path)
    return merged


def _ledger_lock_path(output_dir: Path) -> Path:
    return Path(output_dir) / ".restore-state.json.lock"


def load_ledger(output_dir: Path, account_uid: str) -> dict:
    ledger_path = Path(output_dir) / "restore-state.json"
    if ledger_path.is_file():
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
        stored_uid = str(data.get("account_uid") or "")
        if stored_uid and str(account_uid) and stored_uid != str(account_uid):
            raise ApiError("Журнал восстановления принадлежит другому аккаунту.")
        if not stored_uid and account_uid:
            data["account_uid"] = str(account_uid)
        data.setdefault("tracks", {})
        data.setdefault("test_runs", {})
        return data
    return {"schema": 1, "account_uid": str(account_uid), "updated_at": now(), "tracks": {}, "test_runs": {}}


def _preserve_concurrent_ignore_flags(ledger: dict, disk_data: dict) -> None:
    """Merge external ignore/unignore toggles made by Telegram bot while pipeline held ledger in memory."""
    disk_tracks = disk_data.get("tracks") if isinstance(disk_data, dict) else None
    if not isinstance(disk_tracks, dict):
        return
    mem_tracks = ledger.setdefault("tracks", {})
    for tid, disk_entry in disk_tracks.items():
        if not isinstance(disk_entry, dict):
            continue
        mem_entry = mem_tracks.get(tid)
        if mem_entry is None:
            if disk_entry.get("status") == "ignored":
                mem_tracks[tid] = copy.deepcopy(disk_entry)
            continue
        disk_ign = str(disk_entry.get("ignored_at") or "")
        mem_ign = str(mem_entry.get("ignored_at") or "")
        disk_unign = str(disk_entry.get("unignored_at") or "")
        mem_unign = str(mem_entry.get("unignored_at") or "")
        if disk_entry.get("status") == "ignored" and disk_ign > mem_ign and disk_ign >= mem_unign:
            mem_entry["status"] = "ignored"
            mem_entry["ignored_at"] = disk_ign
            if not disk_entry.get("preview_file"):
                mem_entry["preview_file"] = ""
            if not disk_entry.get("preview_source_file"):
                mem_entry["preview_source_file"] = ""
        elif (
            mem_entry.get("status") == "ignored"
            and disk_entry.get("status") != "ignored"
            and disk_unign > mem_ign
        ):
            mem_entry["status"] = disk_entry.get("status") or "pending"
            mem_entry["unignored_at"] = disk_unign
            mem_entry.pop("ignored_at", None)


def save_ledger(output_dir: Path, ledger: dict) -> None:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    ledger_path = output_dir / "restore-state.json"
    with blocking_file_lock(_ledger_lock_path(output_dir)):
        disk_data = read_json(ledger_path) if ledger_path.is_file() else {}
        if disk_data and str(disk_data.get("account_uid") or "") == str(ledger.get("account_uid") or ""):
            _preserve_concurrent_ignore_flags(ledger, disk_data)
        ledger["updated_at"] = now()
        dump_json(ledger_path, ledger)
        invalidate_json_cache(ledger_path)


def mutate_ledger_track(output_dir: Path, account_uid: str, track_id: str, mutator) -> dict:
    """Atomically modify a single track entry in restore-state.json under the shared ledger lock."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    ledger_path = output_dir / "restore-state.json"
    tid = base_id(str(track_id))
    with blocking_file_lock(_ledger_lock_path(output_dir)):
        data = read_json(ledger_path) if ledger_path.is_file() else {}
        if not data.get("account_uid"):
            data["account_uid"] = str(account_uid)
        data.setdefault("schema", 1)
        data.setdefault("tracks", {})
        data.setdefault("test_runs", {})
        mutator(data["tracks"], tid)
        data["updated_at"] = now()
        dump_json(ledger_path, data)
        invalidate_json_cache(ledger_path)
        return data


def is_track_ignored_on_disk(output_dir: Path, track_id: str) -> bool:
    """Re-check on-disk restore-state.json to detect mid-run 'ignore' clicks from Telegram bot."""
    ledger_path = Path(output_dir) / "restore-state.json"
    if not ledger_path.is_file():
        return False
    disk = read_json(ledger_path)
    entry = (disk.get("tracks") or {}).get(base_id(str(track_id))) or {}
    return entry.get("status") == "ignored"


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
    stage_cb=None,
) -> dict:
    """Resolve either an alternate Yandex catalog track or a verified local MP3 with exact metadata/cover."""
    from .restore import (
        candidate_files,
        catalog_cover_uri,
        cover_index,
        matches,
        matches_isrc,
        probe,
        probe_cached,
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

    if not all(tags[k] for k in ("title", "artist")):
        entry.update(status="metadata_incomplete", last_error="Недостаточно метаданных (нет названия или исполнителя).")
        return entry

    def _stage(msg: str) -> None:
        if stage_cb is not None:
            try:
                stage_cb(msg)
            except Exception:
                pass

    # Enrich missing duration_ms / album via iTunes/Deezer when Yandex stripped metadata from old gray tracks.
    enriched_cover_url = ""
    duration_was_enriched = False
    if not tags.get("duration_ms") and allow_external:
        _stage("🔍 Уточняю длительность и релиз (iTunes/Deezer)…")
        enriched = enrich_missing_metadata(source_meta)
        if enriched.get("duration_ms"):
            tags["duration_ms"] = enriched["duration_ms"]
            source_meta["duration_ms"] = enriched["duration_ms"]
            entry["duration_ms"] = enriched["duration_ms"]
            duration_was_enriched = True
        if enriched.get("album") and not tags.get("album"):
            tags["album"] = enriched["album"]
            source_meta["album"] = enriched["album"]
            entry["album"] = enriched["album"]
        enriched_cover_url = enriched.get("artwork_url") or ""

    # 1. Try finding the exact version under another available ID in Yandex Music catalog.
    _stage("🔍 Ищу дубликат в каталоге Яндекса…")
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

    # Reuse already prepared MP3 only if valid, matches tags, AND passes spectral quality check.
    manual_sources = load_manual_sources(library_dir)
    manual_entry = manual_sources.get(base_id(track_id))
    manual_cover_sig = _manual_cover_signature(manual_entry, library_dir)
    mp3_name = re.sub(r"[^A-Za-z0-9_-]", "_", track_id) + ".mp3"
    mp3_path = output_dir / mp3_name
    dur_ms = tags.get("duration_ms") or 0
    tol_ms = max(3500, int(dur_ms * 0.02)) if dur_ms else 4000
    cover_changed = bool(manual_cover_sig) and entry.get("manual_cover_sig", "") != manual_cover_sig
    can_reuse_cache = (
        not cover_changed
        and (
            not manual_entry
            or (not manual_entry.get("url") and not manual_entry.get("file"))
            or (manual_entry.get("url") and entry.get("source_origin") == "manual_url" and entry.get("source_url") == manual_entry["url"])
            or (manual_entry.get("file") and entry.get("source_origin") == "manual_file" and entry.get("source_url") == manual_entry["file"])
        )
    )
    if mp3_path.is_file() and can_reuse_cache:
        try:
            existing_info = probe(mp3_path)
            cache_tol = tol_ms
            cache_tags = dict(tags)
            if entry.get("match_mode") in ("unmixed_full_version", "manual_url", "no_duration") or not dur_ms:
                actual_ms = float(existing_info["format"].get("duration") or 0) * 1000.0
                if (entry.get("match_mode") in ("manual_url", "no_duration") or not dur_ms) and actual_ms >= 5000.0:
                    cache_tags["duration_ms"] = actual_ms
                    cache_tol = 4000
                elif dur_ms and dur_ms * 0.85 <= actual_ms <= min(600000.0, dur_ms * 2.5):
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
    custom_cover_url = (manual_entry.get("cover_url") or "") if manual_entry else ""
    custom_cover_file = (manual_entry.get("cover_file") or "") if manual_entry else ""

    if library_dir.is_dir():
        local_sources = []
        for path in candidate_files(library_dir):
            if path.name.startswith("telegram_"):
                continue
            try:
                local_sources.append((path, probe_cached(path)))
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
                file_info = probe_cached(manual_file)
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
                preview_path = _save_preview_audio(manual_file, output_dir, track_id)
                reasons = ", ".join(q.get("reject_reasons") or []) or "низкое качество звука"
                entry.update(
                    status="low_audio_quality",
                    preview_file=str(preview_path) if preview_path else str(manual_file),
                    preview_source_file=str(manual_file),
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
            entry["match_delta_s"] = round(abs(actual_dur_s - dur_ms / 1000.0), 2) if dur_ms else 0.0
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
            preview_source = _save_rejected_source(dl_path, output_dir, track_id)
            preview_path = _save_preview_audio(dl_path, output_dir, track_id)
            shutil.rmtree(dl_dir, ignore_errors=True)
            reasons = ", ".join(q.get("reject_reasons") or []) or "низкое качество звука"
            entry.update(
                status="low_audio_quality",
                preview_file=str(preview_path) if preview_path else "",
                preview_source_file=str(preview_source) if preview_source else "",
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
        entry["match_delta_s"] = round(abs(dl_meta["actual_duration_s"] - dur_ms / 1000.0), 2) if dur_ms else 0.0

    # Reuse already downloaded quality-verified audio when retrying after missing_cover (e.g. user sent a cover photo).
    pending_audio = entry.get("pending_audio_file") or ""
    manual_overrides_audio = bool(manual_entry and (manual_entry.get("url") or manual_entry.get("file")))
    if audio_path is None and pending_audio and not manual_overrides_audio:
        p_audio = Path(pending_audio)
        if p_audio.is_file() and _is_inside_dir(p_audio, output_dir):
            try:
                p_info = probe(p_audio)
                if float(p_info["format"].get("duration") or 0) >= 5.0:
                    audio_path = p_audio
                    audio_info = p_info
                    source_origin = entry.get("pending_source_origin") or entry.get("source_origin") or "soundcloud"
                    source_url = entry.get("pending_source_url") or entry.get("source_url") or ""
                    match_mode = entry.get("pending_match_mode") or entry.get("match_mode") or "exact"
                    fallback_thumb = entry.get("pending_fallback_thumb") or ""
                    fallback_is_yt = bool(entry.get("pending_fallback_is_yt", False))
                    notify(f"[{track_id}] Использую уже скачанный и проверенный аудиофайл, добавляю обложку...")
            except (OSError, ValueError, subprocess.SubprocessError):
                entry["pending_audio_file"] = ""

    if audio_path is None and allow_external:
        _stage("🌐 Ищу на SoundCloud, YouTube и Bandcamp…")
        notify(f"[{track_id}] Ищу на SoundCloud, YouTube и Bandcamp: {tags['artist']} - {tags['title']}...")
        search_net_errors: list[str] = []
        candidates = search_external_candidates(source_meta, error_sink=search_net_errors)
        if not candidates and duration_was_enriched and not search_net_errors:
            # If iTunes/Deezer duration came from an edit/alt cut, retry external search without duration lock.
            relaxed_meta = {**source_meta, "duration_ms": None}
            candidates = search_external_candidates(relaxed_meta, error_sink=search_net_errors)
            if candidates:
                tags["duration_ms"] = None
                dur_ms = 0
        if not candidates and search_net_errors:
            entry.update(
                status="network_error",
                last_error="Временный обрыв сети/SSL при поиске на внешних площадках (повторится автоматически).",
            )
            return entry
        dl_dir = output_dir / "downloads" / re.sub(r"[^A-Za-z0-9_-]", "_", track_id)
        if candidates:
            _stage("⬇️ Скачиваю и проверяю качество звука…")
        winner_path, dl_meta, compared, err_msg = select_best_external_audio(
            candidates, dl_dir, tags["duration_ms"], probe, notify=notify,
        )
        if compared:
            entry["quality_candidates"] = compared
        if winner_path is None:
            if dl_meta and dl_meta.get("audio_quality"):
                q = dl_meta["audio_quality"]
                entry["audio_quality"] = q
                # Keep original rejected file (for lossless approval) AND compact MP3 preview for Telegram audition.
                rej = dl_meta.get("rejected_file")
                rej_path = Path(rej) if rej and Path(rej).is_file() else None
                preview_source = _save_rejected_source(rej_path, output_dir, track_id) if rej_path else None
                preview_path = _save_preview_audio(rej_path, output_dir, track_id) if rej_path else None
                shutil.rmtree(dl_dir, ignore_errors=True)
                entry.update(
                    status="low_audio_quality",
                    preview_file=str(preview_path) if preview_path else "",
                    preview_source_file=str(preview_source) if preview_source else "",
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
        entry["match_delta_s"] = round(abs(dl_meta["actual_duration_s"] - dur_ms / 1000.0), 2) if dur_ms else 0.0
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

    # 3. Resolve best release artwork (manual cover file/URL -> Yandex -> local sidecar -> iTunes/Deezer -> source thumbnail).
    _stage("🎨 Подбираю обложку и собираю MP3…")
    artwork_path = None
    cover_source = ""
    if custom_cover_file:
        cpath = Path(custom_cover_file)
        if not cpath.is_absolute():
            cpath = Path(library_dir) / cpath
        if cpath.is_file():
            try:
                artwork_path = prepare_local_cover(cpath, output_dir / "covers")
                cover_source = "manual_cover_file"
            except Exception as exc:
                logger.warning("Не удалось использовать ручную обложку %s: %s", cpath, exc)
                artwork_path = None
    if artwork_path is None and custom_cover_url:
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
    if artwork_path is None and enriched_cover_url:
        try:
            artwork_path = download_image(enriched_cover_url, output_dir / "covers", crop_square=False)
            cover_source = "enriched_release"
        except Exception:
            artwork_path = None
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
        if audio_path is not None and _is_inside_dir(Path(audio_path), output_dir):
            entry["pending_audio_file"] = str(audio_path)
            entry["pending_source_origin"] = source_origin
            entry["pending_source_url"] = source_url
            entry["pending_match_mode"] = match_mode
            entry["pending_fallback_thumb"] = fallback_thumb
            entry["pending_fallback_is_yt"] = fallback_is_yt
        entry.update(status="missing_cover", last_error="Не удалось найти обложку исходного релиза.")
        return entry

    # 4. Prepare verified MP3 with exact Yandex tags and cover art.
    mp3_tags = dict(tags)
    mp3_tol = tol_ms
    if (match_mode in ("unmixed_full_version", "manual_url", "no_duration") or not mp3_tags.get("duration_ms")) and audio_info:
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
        manual_cover_sig=manual_cover_sig,
        pending_audio_file="",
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


def _cleanup_orphan_ugc_stub(client: YandexWriteClient, uid: str, playlist_kind: str, stub_id: str) -> None:
    """Remove an empty/failed UGC stub from playlist before retrying with a fresh upload-url."""
    if not stub_id or not playlist_kind:
        return
    try:
        pl = client.get_playlist(uid, playlist_kind)
        idx = _find_in_playlist(pl, stub_id)
        if idx is not None:
            client.change_playlist(uid, playlist_kind, pl["revision"], [
                {"op": "delete", "from": idx, "to": idx + 1},
            ])
    except Exception as exc:
        logger.debug("Не удалось удалить пустую UGC-заготовку %s из %s:%s: %s", stub_id, uid, playlist_kind, exc)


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
            # Single upload attempt per upload-url so outer retry doesn't multiply into 2x3=6 uploads.
            try:
                client.ugc_upload_file(upload_info["post-target"], mp3_path, filename=filename, attempts=1)
            except TypeError:
                client.ugc_upload_file(upload_info["post-target"], mp3_path, filename=filename)
            last_upload_exc = None
            break
        except ApiError as exc:
            last_upload_exc = exc
            if upload_try == 0 and exc.status in (None, 429, 500, 502, 503, 504):
                _cleanup_orphan_ugc_stub(client, uid, upload_playlist_kind, copy_id)
                entry["copy_track_id"] = ""
                save_ledger(output_dir, ledger)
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
    """Signature of generic local audio files only (ignoring manual-sources.json, dotfiles, locks, and telegram_*)."""
    if not directory.is_dir():
        return ""
    items = []
    for p in directory.rglob("*"):
        if not p.is_file() or p.is_symlink():
            continue
        name = p.name
        if (
            name == "manual-sources.json"
            or name.startswith(".")
            or name.endswith(".lock")
            or name.startswith("telegram_")
        ):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        items.append(f"{p.relative_to(directory)}:{st.st_size}:{int(st.st_mtime)}")
    items.sort()
    return "|".join(items)


def _manual_cover_signature(manual_entry: dict | None, library_dir: Path) -> str:
    """Signature of only the manual cover fields (cover_url / cover_file) to detect custom cover updates."""
    if not manual_entry:
        return ""
    cover_part = ""
    if manual_entry.get("cover_file"):
        cf = Path(manual_entry["cover_file"])
        if not cf.is_absolute():
            cf = Path(library_dir) / cf
        cover_part = f"{manual_entry['cover_file']}:{_file_signature(cf)}"
    cover_url = str(manual_entry.get("cover_url") or "")
    if not cover_part and not cover_url:
        return ""
    return f"{cover_url}|{cover_part}"


def _manual_entry_signature(manual_entry: dict | None, library_dir: Path) -> str:
    """Per-track manual source signature so adding a link/file/cover for track A only resets cooldown for track A."""
    if not manual_entry:
        return ""
    file_part = ""
    if manual_entry.get("file"):
        f = Path(manual_entry["file"])
        if not f.is_absolute():
            f = Path(library_dir) / f
        file_part = f"{manual_entry['file']}:{_file_signature(f)}"
    cover_part = ""
    if manual_entry.get("cover_file"):
        cf = Path(manual_entry["cover_file"])
        if not cf.is_absolute():
            cf = Path(library_dir) / cf
        cover_part = f"{manual_entry['cover_file']}:{_file_signature(cf)}"
    return "|".join([
        str(manual_entry.get("url") or ""),
        file_part,
        str(manual_entry.get("cover_url") or ""),
        cover_part,
        "1" if manual_entry.get("skip_quality_check") else "0",
    ])


def _file_signature(path: Path) -> str:
    if not path.is_file():
        return ""
    st = path.stat()
    return f"{st.st_size}:{int(st.st_mtime)}"


def _save_rejected_source(source_path: Path, output_dir: Path, track_id: str) -> Path | None:
    """Preserve the original rejected candidate audio file without re-encoding so approval avoids double lossy transcoding."""
    try:
        src = Path(source_path)
        if not src.is_file():
            return None
        previews_dir = Path(output_dir) / "previews"
        previews_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(track_id))
        ext = src.suffix.lower() or ".audio"
        target = previews_dir / f"{safe_id}.orig{ext}"
        shutil.copy2(src, target)
        return target if target.is_file() else None
    except Exception as exc:
        logger.debug("Не удалось сохранить исходник отклоненного файла %s: %s", track_id, exc)
        return None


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
    except Exception as exc:
        logger.debug("Не удалось собрать предпрослушку %s: %s", track_id, exc)
    return None


def _is_inside_dir(path: Path, parent_dir: Path) -> bool:
    try:
        return path.resolve().is_relative_to(parent_dir.resolve())
    except OSError:
        return False


def _cleanup_track_artifacts(output_dir: Path, entry: dict, *, library_dir: Path | None = None) -> None:
    """Remove temporary downloaded audio, previews, prepared MP3, and consumed manual sources after restore."""
    tid = str(entry["source_track_id"])
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", tid)
    out_root = Path(output_dir).resolve()
    dl_dir = out_root / "downloads" / safe_id
    if dl_dir.exists():
        shutil.rmtree(dl_dir, ignore_errors=True)
    for field in ("prepared_file", "preview_file", "preview_source_file", "pending_audio_file"):
        fpath = entry.get(field)
        if fpath:
            target = Path(fpath)
            # Never delete user-owned files outside output_dir (e.g. local audio in data/manual-files).
            if _is_inside_dir(target, out_root):
                target.unlink(missing_ok=True)
            entry[field] = ""
    if library_dir is not None:
        lib = Path(library_dir)
        remove_manual_source(tid, lib)
        if lib.is_dir():
            for pattern in (f"telegram_{safe_id}.*", f"telegram_cover_{safe_id}.*"):
                for tg_file in lib.glob(pattern):
                    if tg_file.is_file():
                        tg_file.unlink(missing_ok=True)
    entry["cleaned_up_at"] = now()


def cleanup_orphaned_artifacts(output_dir: Path, library_dir: Path, ledger: dict | None = None) -> dict:
    """Housekeeping: clean stale covers, orphaned telegram_* audio files, and dangling manual-sources entries."""
    removed = {"covers": 0, "telegram_files": 0, "manual_entries": 0}
    tracks = (ledger or {}).get("tracks") or {}

    # 1. Clean covers not referenced by any active non-restored queue entry.
    covers_dir = Path(output_dir) / "covers"
    if covers_dir.is_dir():
        active_covers: set[Path] = set()
        for item in tracks.values():
            if item.get("status") not in ("restored", "ignored", "available_again"):
                cf = item.get("cover_file")
                if cf:
                    try:
                        active_covers.add(Path(cf).resolve())
                    except OSError:
                        pass
        for path in covers_dir.iterdir():
            if path.is_file() and path.resolve() not in active_covers:
                try:
                    path.unlink()
                    removed["covers"] += 1
                except OSError:
                    pass

    # 2. Clean orphaned telegram_<id>.* files for already restored or ignored tracks.
    lib = Path(library_dir)
    if lib.is_dir():
        done_ids = {
            re.sub(r"[^A-Za-z0-9_-]", "_", str(tid))
            for tid, item in tracks.items()
            if item.get("status") in ("restored", "ignored", "available_again")
        }
        for path in lib.glob("telegram_*.*"):
            if not path.is_file():
                continue
            stem = path.stem[len("telegram_cover_"):] if path.stem.startswith("telegram_cover_") else path.stem[len("telegram_"):]
            if stem in done_ids:
                try:
                    path.unlink()
                    removed["telegram_files"] += 1
                except OSError:
                    pass

    # 3. Clean manual-sources.json entries for already-restored tracks or missing local files.
    ms_path = lib / "manual-sources.json"
    if ms_path.is_file():
        def _prune_manual(data: dict) -> dict:
            for key in list(data.keys()):
                if not isinstance(key, str) or key.startswith("_"):
                    continue
                tid = base_id(key.strip())
                item = tracks.get(tid) or {}
                val = data.get(key)
                if item.get("status") in ("restored", "ignored", "available_again"):
                    data.pop(key, None)
                    removed["manual_entries"] += 1
                    continue
                if isinstance(val, dict) and not val.get("url"):
                    has_file = bool(val.get("file"))
                    has_cover = bool(val.get("cover_file"))
                    if has_file or has_cover:
                        file_ok = False
                        cover_ok = False
                        if has_file:
                            fpath = Path(val["file"])
                            if not fpath.is_absolute():
                                fpath = lib / fpath
                            file_ok = fpath.is_file()
                        if has_cover:
                            cpath = Path(val["cover_file"])
                            if not cpath.is_absolute():
                                cpath = lib / cpath
                            cover_ok = cpath.is_file()
                        if not file_ok and not cover_ok and not val.get("cover_url"):
                            data.pop(key, None)
                            removed["manual_entries"] += 1
            return data

        try:
            update_json_locked(ms_path, _prune_manual)
        except Exception as exc:
            logger.debug("Ошибка очистки manual-sources.json: %s", exc)
    return removed


def _cooldown_active(entry: dict, library_sig: str, cookies_sig: str, manual_sig: str = "") -> bool:
    if entry.get("status") not in ("source_not_found", "low_audio_quality"):
        return False
    next_retry = entry.get("next_retry_at")
    if not next_retry:
        return False
    # Break cooldown immediately if generic local audio files, YouTube cookies, or THIS track's manual source changed.
    if (
        entry.get("retry_library_sig", "") != library_sig
        or entry.get("retry_cookies_sig", "") != cookies_sig
        or entry.get("retry_manual_sig", "") != manual_sig
    ):
        return False
    try:
        target = datetime.fromisoformat(next_retry)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) < target
    except ValueError:
        return False


def _set_retry_cooldown(entry: dict, days: int, library_sig: str, cookies_sig: str, manual_sig: str = "") -> None:
    if days > 0 and entry.get("status") in ("source_not_found", "low_audio_quality"):
        entry["next_retry_at"] = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        entry["retry_library_sig"] = library_sig
        entry["retry_cookies_sig"] = cookies_sig
        entry["retry_manual_sig"] = manual_sig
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
    library_dir: Path | None = None,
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
            _cleanup_track_artifacts(output_dir, entry, library_dir=library_dir)
        elif library_dir is not None:
            remove_manual_source(entry["source_track_id"], library_dir)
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


class _IndexedPresentTrack:
    __slots__ = (
        "tid", "base_tid", "rec", "is_upload", "title", "ver", "fn", "album",
        "artists", "dur", "isrc", "blob_norm", "blob_tr", "base_norm", "base_tr",
        "fn_tr", "core", "nums_base", "nums_core", "flags",
    )

    def __init__(self, ptid: str, prec: dict):
        from .matching import normalize
        from .sources import clean_title_core, ext_version_flags, numbers_in, split_artists_list

        pm = prec.get("metadata") or {}
        self.tid = str(ptid)
        self.base_tid = base_id(ptid)
        self.rec = prec
        self.is_upload = bool(pm.get("is_upload") or pm.get("filename"))
        self.title = str(pm.get("title") or "")
        self.ver = str(pm.get("version") or "")
        self.fn = str(pm.get("filename") or "")
        self.album = str(pm.get("album") or "")
        self.artists = split_artists_list(pm.get("artists") or [])
        self.dur = pm.get("duration_ms") or 0
        self.isrc = normalize(pm.get("isrc") or "")
        self.flags = ext_version_flags(self.title, self.ver, album=self.album)
        if self.is_upload:
            blob_raw = " ".join([self.title, self.fn, *self.artists])
            self.blob_norm = normalize(blob_raw)
            self.blob_tr = _translit_norm(blob_raw)
            stripped = _strip_all_brackets(self.title or self.fn)
            self.base_norm = normalize(stripped)
            self.base_tr = _translit_norm(stripped)
            self.fn_tr = _translit_norm(self.fn)
            self.nums_base = numbers_in(self.base_norm)
            self.core = ""
            self.nums_core = []
        else:
            self.blob_norm = ""
            self.blob_tr = ""
            self.base_norm = ""
            self.base_tr = ""
            self.fn_tr = ""
            self.nums_base = []
            self.core = clean_title_core(self.title, self.ver, album=self.album)
            self.nums_core = numbers_in(self.core)


class PresentLibraryIndex:
    """Pre-indexed lookup of available ('present') tracks so list_existing_unavailable runs in ~O(U) instead of O(U*T)."""

    def __init__(self, state: dict):
        from .matching import normalize

        self.by_isrc: dict[str, list[_IndexedPresentTrack]] = {}
        self.by_artist_token: dict[str, list[_IndexedPresentTrack]] = {}
        self.by_title_token: dict[str, list[_IndexedPresentTrack]] = {}
        self.uploads: list[_IndexedPresentTrack] = []
        self.all_present: list[_IndexedPresentTrack] = []

        for ptid, prec in (state.get("tracks") or {}).items():
            if not isinstance(prec, dict) or prec.get("status") != "present":
                continue
            item = _IndexedPresentTrack(str(ptid), prec)
            self.all_present.append(item)
            if item.isrc:
                self.by_isrc.setdefault(item.isrc, []).append(item)
            if item.is_upload:
                self.uploads.append(item)
                tokens = set(item.blob_norm.split()) | set(item.blob_tr.split())
                for tok in tokens:
                    if len(tok) >= 3:
                        self.by_artist_token.setdefault(tok, []).append(item)
            else:
                for a in item.artists:
                    for tok in normalize(a).split():
                        if len(tok) >= 2:
                            self.by_artist_token.setdefault(tok, []).append(item)
                for tok in item.core.split():
                    if len(tok) >= 3:
                        self.by_title_token.setdefault(tok, []).append(item)

    def find_copy(self, meta: dict, *, exclude_track_id: str = "") -> tuple[str, dict] | None:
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
        src_core_nums = numbers_in(src_core)
        src_flags = ext_version_flags(src_title, src_ver, album=src_album)
        src_artists_norm = [normalize(a) for a in src_artists if normalize(a)]
        src_artists_tr = [_translit_norm(a) for a in src_artists if _translit_norm(a)]
        excl = base_id(exclude_track_id) if exclude_track_id else ""

        # Gather candidate subset via inverted index (ISRC + artist tokens + title tokens + small uploads pool).
        candidates: list[_IndexedPresentTrack] = []
        seen: set[int] = set()

        def _add(pool: list[_IndexedPresentTrack] | None) -> None:
            if not pool:
                return
            for entry in pool:
                eid = id(entry)
                if eid not in seen:
                    seen.add(eid)
                    candidates.append(entry)

        if src_isrc:
            _add(self.by_isrc.get(src_isrc))
        for a in src_artists_norm:
            for tok in a.split():
                if len(tok) >= 2:
                    _add(self.by_artist_token.get(tok))
        for a in src_artists_tr:
            for tok in a.split():
                if len(tok) >= 3:
                    _add(self.by_artist_token.get(tok))
        for tok in src_core.split():
            if len(tok) >= 3:
                _add(self.by_title_token.get(tok))
        # Always include uploads if there are relatively few (covers short/fuzzy artist typos).
        if len(self.uploads) <= 150:
            _add(self.uploads)

        for p in candidates:
            if excl and p.base_tid == excl:
                continue
            if p.is_upload:
                artist_ok = (
                    (bool(p.artists) and artist_match_score(src_artists, p.artists) >= 0.85)
                    or any(len(a) >= 3 and _phrase_in_text(a, p.blob_norm) for a in src_artists_norm)
                    or any(len(a) >= 3 and _phrase_in_text(a, p.blob_tr) for a in src_artists_tr)
                )
                if not artist_ok:
                    continue
                title_ok = (
                    (src_nums == p.nums_base and similarity(src_base, p.base_norm) >= 0.85)
                    or (src_nums == p.nums_base and similarity(src_base_tr, p.base_tr) >= 0.85)
                    or _phrase_in_text(src_base, p.blob_norm)
                    or _phrase_in_text(src_base_tr, p.fn_tr)
                )
                if not title_ok:
                    continue
                extra_flags = p.flags - src_flags - {"mixed"}
                if extra_flags:
                    continue
                if src_dur and p.dur and abs(p.dur - src_dur) > max(15000, src_dur * 0.15):
                    continue
                return p.tid, p.rec
            else:
                if src_isrc and p.isrc:
                    if src_isrc == p.isrc and (not src_dur or not p.dur or abs(p.dur - src_dur) <= 5000):
                        return p.tid, p.rec
                    continue
                if not p.core or src_core_nums != p.nums_core:
                    continue
                if similarity(src_core, p.core) < 0.92:
                    continue
                if src_flags != p.flags:
                    continue
                if not p.artists:
                    continue
                primary_ok = similarity(src_artists[0], p.artists[0]) >= 0.85 or any(
                    similarity(src_artists[0], pa) >= 0.90 for pa in p.artists
                )
                if not primary_ok or artist_match_score(src_artists, p.artists) < 0.85:
                    continue
                if src_dur and p.dur and abs(p.dur - src_dur) > 5000:
                    continue
                return p.tid, p.rec
        return None


_PRESENT_INDEX_CACHE: dict[tuple[int, str, int], PresentLibraryIndex] = {}
_PRESENT_INDEX_LOCK = Lock()


def get_present_library_index(state: dict) -> PresentLibraryIndex:
    """Return a cached PresentLibraryIndex for state (keyed by state identity, updated_at, track count)."""
    tracks = state.get("tracks") or {}
    key = (id(state), str(state.get("updated_at") or ""), len(tracks))
    with _PRESENT_INDEX_LOCK:
        cached = _PRESENT_INDEX_CACHE.get(key)
        if cached is not None:
            return cached
    index = PresentLibraryIndex(state)
    with _PRESENT_INDEX_LOCK:
        if len(_PRESENT_INDEX_CACHE) >= 4:
            _PRESENT_INDEX_CACHE.clear()
        _PRESENT_INDEX_CACHE[key] = index
    return index


def find_present_library_copy(state: dict, meta: dict, *, exclude_track_id: str = "") -> tuple[str, dict] | None:
    """Detect whether the user already has an available copy (manual UGC upload or catalog duplicate) in their library."""
    return get_present_library_index(state).find_copy(meta, exclude_track_id=exclude_track_id)


def list_existing_unavailable(state: dict, *, ledger: dict | None = None, include_duplicates: bool = False) -> list[dict]:
    """Return currently unavailable tracks from before monitoring started, excluding already-present manual copies."""
    tracked_losses = {
        str(ev.get("track_id"))
        for ev in (state.get("events") or [])
        if ev.get("kind") == "platform_unavailable"
    }
    ledger_tracks = (ledger or {}).get("tracks") or {}
    present_index = None if include_duplicates else get_present_library_index(state)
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
        if present_index is not None and present_index.find_copy(meta, exclude_track_id=tid_s):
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
    ledger: dict | None = None,
) -> dict[str, dict]:
    """Merge memberships across repeated loss events, plus active queued ledger items and opt-in pre-existing gray tracks."""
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

    # Include tracks already present in the restore ledger (e.g., previously-unavailable tracks
    # that entered 'Требуют внимания' and are waiting to be retried).
    if not only_track_id and ledger:
        for tid, item in (ledger.get("tracks") or {}).items():
            tid_s = str(tid)
            if tid_s in losses:
                continue
            if item.get("status") in ("restored", "ignored", "available_again"):
                continue
            synth = _synthetic_loss_event(state, tid_s)
            if synth is not None:
                losses[tid_s] = synth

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
    progress_cb=None,
) -> dict:
    """Full daily pipeline: verify each missing ID -> find/prepare copy -> optionally apply to real playlists."""
    from .__main__ import locked

    output_dir = Path(output_dir).resolve()
    library_dir = Path(library_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    library_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    library_sig = _dir_signature(library_dir)
    manual_sources_map = load_manual_sources(library_dir)
    browser_cfg = str(load_restore_config().get("youtube_cookies_browser") or "").strip().lower()
    cookies_sig = f"{_file_signature(YOUTUBE_COOKIES_FILE)}|browser:{browser_cfg}"

    uid = client.account_uid()
    if str(uid) != str(state["account_uid"]):
        raise ApiError("Аккаунт Яндекса отличается от аккаунта каталога.")

    upgraded_ids: list[str] = []
    session_restored: list[str] = []
    session_ready: list[str] = []
    session_failed: list[str] = []
    cooldown_skipped = 0

    def _emit_progress(index: int, total: int, label: str, stage: str) -> None:
        if progress_cb is None:
            return
        try:
            progress_cb({
                "kind": "restore",
                "index": index,
                "total": total,
                "track": label,
                "stage": stage,
                "restored": list(session_restored),
                "ready": list(session_ready),
                "failed": list(session_failed),
            })
        except Exception:
            pass

    with locked(output_dir):
        ledger = load_ledger(output_dir, uid)
        losses = _latest_loss_events(
            state,
            include_existing_unavailable=include_existing_unavailable,
            only_track_id=only_track_id,
            ledger=ledger,
        )

        # Pre-calculate actionable track count for accurate progress reporting (e.g. "3 из 10").
        actionable_ids: list[str] = []
        for tid in losses:
            if only_track_id and tid != only_track_id:
                continue
            tr = state["tracks"].get(tid)
            if not tr or tr.get("status") != "unavailable":
                continue
            existing_led = ledger["tracks"].get(tid) or {}
            if not only_track_id and existing_led.get("status") == "ignored":
                continue
            if existing_led.get("status") == "restored" and existing_led.get("playback_verified"):
                continue
            if not only_track_id and not existing_led.get("copy_track_id"):
                existing_copy = find_present_library_copy(state, tr.get("metadata") or {}, exclude_track_id=tid)
                if existing_copy is not None:
                    present_members = set((existing_copy[1].get("memberships") or {}).keys())
                    dests_preview = _merge_destinations(
                        existing_led.get("destinations") or {},
                        _destinations_from_event(state, losses[tid]),
                    )
                    needed_members = {
                        cid for cid, d in dests_preview.items()
                        if d.get("kind") in ("likes", "owned_playlist")
                    }
                    if not needed_members or needed_members.issubset(present_members):
                        continue
            msig = _manual_entry_signature(manual_sources_map.get(base_id(tid)), library_dir)
            if not force_retry and _cooldown_active(existing_led, library_sig, cookies_sig, msig):
                continue
            actionable_ids.append(tid)
        total_actionable = len(actionable_ids)
        actionable_pos = {tid: idx + 1 for idx, tid in enumerate(actionable_ids)}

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
            track_label = f"{entry.get('artist') or ''} – {entry.get('title') or track_id}".strip(" –")

            # Skip tracks explicitly ignored by the user (including mid-run clicks) unless manually targeted.
            if not only_track_id and (entry.get("status") == "ignored" or is_track_ignored_on_disk(output_dir, track_id)):
                entry["status"] = "ignored"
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
                    _cleanup_track_artifacts(output_dir, entry, library_dir=library_dir)
                    save_ledger(output_dir, ledger)
                if apply_writes and upgrade_ugc_to_yandex_catalog and entry.get("strategy") == "ugc_upload":
                    if upgrade_ugc_to_yandex_official(
                        client, uid, entry, ledger, output_dir,
                        force_check=force_retry, notify=notify,
                    ):
                        upgraded_ids.append(track_id)
                continue

            # Respect cooldown for previously unfound / low-quality tracks unless local files, cookies,
            # or THIS track's manual source changed.
            manual_sig = _manual_entry_signature(manual_sources_map.get(base_id(track_id)), library_dir)
            if not force_retry and _cooldown_active(entry, library_sig, cookies_sig, manual_sig):
                cooldown_skipped += 1
                continue

            cur_idx = actionable_pos.get(track_id, 1)
            cur_total = max(total_actionable, cur_idx)
            _emit_progress(cur_idx, cur_total, track_label, "🔍 Проверяю доступность в Яндексе…")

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
                session_failed.append(track_label)
                continue

            # If copy_track_id was already recorded from a previous interrupted run, check it carefully!
            existing_copy_id = entry.get("copy_track_id") or ""
            copy_state = _check_existing_copy(client, existing_copy_id)
            if copy_state == "transient_error":
                entry.update(status="partial" if any(
                    d.get("status") == "done" for d in (entry.get("destinations") or {}).values()
                ) else "failed", last_error=f"Временная ошибка проверки копии {existing_copy_id}; отложено до следующего запуска.")
                save_ledger(output_dir, ledger)
                session_failed.append(track_label)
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
                        stage_cb=lambda msg, _i=cur_idx, _t=cur_total, _l=track_label: _emit_progress(_i, _t, _l, msg),
                    )
                    _set_retry_cooldown(entry, retry_not_found_days, library_sig, cookies_sig, manual_sig)
                    save_ledger(output_dir, ledger)

            # Re-check if user clicked 'Не восстанавливать' while audio was downloading.
            if not only_track_id and is_track_ignored_on_disk(output_dir, track_id):
                entry["status"] = "ignored"
                save_ledger(output_dir, ledger)
                continue

            if apply_writes and entry.get("status") in ("ready", "copy_ready", "partial", "failed"):
                if entry.get("strategy") in ("ugc_upload", "yandex_catalog"):
                    _emit_progress(cur_idx, cur_total, track_label, "⬆️ Загружаю в Яндекс и добавляю в плейлисты…")
                    try:
                        apply_track_restore(
                            client, uid, entry, ledger, output_dir,
                            cleanup_after_restore=cleanup_after_restore,
                            library_dir=library_dir,
                            notify=notify,
                        )
                    except ApiError as exc:
                        entry.update(status="failed", last_error=str(exc))
                        save_ledger(output_dir, ledger)

            final_st = entry.get("status")
            if final_st == "restored":
                session_restored.append(track_label)
            elif not apply_writes and final_st in ("ready", "copy_ready"):
                session_ready.append(track_label)
            elif final_st not in ("ignored", "available_again"):
                session_failed.append(track_label)
            _emit_progress(cur_idx, cur_total, track_label, "✅ Готово" if final_st == "restored" else "Обработан")

        save_ledger(output_dir, ledger)

        # Also write queue.json summary for compatibility and quick inspection.
        items_list = list(ledger["tracks"].values())
        report = {
            "catalog_updated_at": state["updated_at"],
            "library": str(library_dir),
            "apply_writes": apply_writes,
            "upgraded": upgraded_ids,
            "session_restored": session_restored,
            "session_ready": session_ready,
            "session_failed": session_failed,
            "cooldown_skipped": cooldown_skipped,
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


def build_dry_run_summary(
    state: dict,
    library_dir: Path,
    output_dir: Path,
    *,
    ledger: dict | None = None,
    include_existing_unavailable: bool = False,
) -> dict:
    """Preview what auto-restore would write without modifying the Yandex Music account."""
    uid = str(state.get("account_uid") or "")
    active_ledger = ledger if ledger is not None else (load_ledger(output_dir, uid) if uid else {"tracks": {}})
    losses = _latest_loss_events(state, include_existing_unavailable=include_existing_unavailable, ledger=active_ledger)
    manual_sources = load_manual_sources(Path(library_dir))
    ledger_tracks = active_ledger.get("tracks") or {}

    planned_tracks: list[dict] = []
    affected_playlists: set[str] = set()
    source_counts: Counter = Counter()

    for tid, event in losses.items():
        track = (state.get("tracks") or {}).get(tid)
        if not track or track.get("status") != "unavailable":
            continue
        existing = ledger_tracks.get(tid) or {}
        if existing.get("status") in ("restored", "ignored", "available_again"):
            continue
        entry = build_track_entry(state, tid, event, existing)
        writable = [
            d for d in (entry.get("destinations") or {}).values()
            if d.get("kind") in ("owned_playlist", "likes") and d.get("status") not in ("done", "playlist_deleted")
        ]
        if not writable:
            continue
        for d in writable:
            affected_playlists.add(d.get("title") or d.get("id"))

        src_label = "поиск (Яндекс / SoundCloud / YouTube / Bandcamp)"
        origin = existing.get("source_origin") or ""
        if existing.get("status") in ("ready", "copy_ready", "partial") and origin:
            src_label = {
                "yandex_catalog": "дубликат в Яндексе (готов)",
                "soundcloud": "SoundCloud (готов)",
                "youtube": "YouTube (готов)",
                "bandcamp": "Bandcamp (готов)",
                "manual_url": "ручная ссылка (готов)",
                "manual_file": "ручной файл (готов)",
                "local_library": "локальный файл (готов)",
            }.get(origin, origin)
        elif base_id(tid) in manual_sources:
            ms = manual_sources[base_id(tid)]
            src_label = "ручной файл" if ms.get("file") else "ручная ссылка"
        source_counts[src_label] += 1
        planned_tracks.append({
            "track_id": tid,
            "title": entry.get("title") or tid,
            "artist": entry.get("artist") or "",
            "source": src_label,
            "destinations": [d.get("title") or d.get("id") for d in writable],
        })

    if not planned_tracks:
        text = "Пробный прогон: сейчас нет пропавших треков для записи в аккаунт. При появлении новых пропаж Vault будет восстанавливать их автоматически."
    else:
        src_parts = [f"{name} ({cnt})" for name, cnt in source_counts.most_common()]
        sample = [f"• {t['artist']} – {t['title']} ({t['source']})" for t in planned_tracks[:6]]
        if len(planned_tracks) > 6:
            sample.append(f"…и еще {len(planned_tracks) - 6}")
        text = (
            f"Пробный прогон (без записи в аккаунт):\n"
            f"Треков к восстановлению: {len(planned_tracks)}\n"
            f"Затронутых коллекций/плейлистов: {len(affected_playlists)}\n"
            f"Источники: {', '.join(src_parts)}\n\n"
            + "\n".join(sample)
        )
    return {
        "track_count": len(planned_tracks),
        "playlist_count": len(affected_playlists),
        "playlists": sorted(affected_playlists),
        "sources": dict(source_counts),
        "tracks": planned_tracks,
        "text": text,
    }


def list_deleted_playlists(state: dict, ledger: dict | None = None) -> list[dict]:
    """Find deleted owned playlists (from state deleted_collections or ledger playlist_deleted) that can be recreated."""
    account_uid = str(state.get("account_uid") or "")
    recreated_map = (ledger or {}).get("recreated_playlists") or {}
    deleted_ids: dict[str, dict] = {}

    # 1. Playlists detected as vanished during monitor scans (works even if playlist had no missing tracks).
    for cid, meta in (state.get("deleted_collections") or {}).items():
        if not isinstance(meta, dict):
            continue
        cid_s = str(cid)
        if cid_s in recreated_map:
            continue
        if str(meta.get("title") or "") == "Восстановление (временный)":
            continue
        deleted_ids[cid_s] = dict(meta)

    # 2. Playlists marked 'playlist_deleted' in the restore ledger.
    for item in ((ledger or {}).get("tracks") or {}).values():
        for cid, dest in (item.get("destinations") or {}).items():
            if dest.get("status") == "playlist_deleted" and dest.get("kind") == "owned_playlist":
                cid_s = str(cid)
                if not dest.get("recreated_playlist_id") and cid_s not in recreated_map:
                    deleted_ids.setdefault(cid_s, {"title": str(dest.get("title") or cid_s)})

    if not deleted_ids:
        return []

    collections = {str(c.get("id")): c for c in (state.get("collections") or []) if isinstance(c, dict)}
    tracks = state.get("tracks") or {}
    result = []
    for cid, info in deleted_ids.items():
        if ":" not in cid:
            continue
        owner_uid = cid.split(":", 1)[0]
        if account_uid and owner_uid != account_uid:
            continue
        col = collections.get(cid) or info
        title = str(col.get("title") or info.get("title") or cid)
        if title == "Восстановление (временный)":
            continue
        count = 0
        for rec in tracks.values():
            members = rec.get("historical_memberships") or rec.get("memberships") or {}
            if cid in members:
                count += 1
        if count <= 0:
            continue
        result.append({
            "playlist_id": cid,
            "title": title,
            "visibility": str(col.get("visibility") or "private"),
            "track_count": count,
            "deleted_at": str(info.get("deleted_at") or ""),
        })
    result.sort(key=lambda x: x["title"].lower())
    return result


def restore_deleted_playlist(
    client: YandexWriteClient,
    state: dict,
    ledger: dict,
    output_dir: Path,
    playlist_id: str,
    *,
    notify=print,
) -> dict:
    """Recreate a deleted owned playlist from the last snapshot in state.json with exact track order."""
    uid = client.account_uid()
    if str(uid) != str(state.get("account_uid") or ""):
        raise ApiError("Аккаунт Яндекса отличается от аккаунта каталога.")

    cid = str(playlist_id)
    collections = {str(c.get("id")): c for c in (state.get("collections") or []) if isinstance(c, dict)}
    col = collections.get(cid) or (state.get("deleted_collections") or {}).get(cid) or {}
    title = str(col.get("title") or "")
    visibility = str(col.get("visibility") or "private")
    if visibility not in ("public", "private"):
        visibility = "private"

    if not title:
        for item in (ledger.get("tracks") or {}).values():
            dest = (item.get("destinations") or {}).get(cid)
            if dest and dest.get("title"):
                title = str(dest["title"])
                break
    title = title or f"Восстановленный плейлист ({cid})"

    # Gather every track that belonged to this playlist from state.json, ordered by saved position.
    ledger_tracks = ledger.get("tracks") or {}
    ordered_rows: list[tuple[int, str, dict]] = []
    for tid, rec in (state.get("tracks") or {}).items():
        members = rec.get("memberships") or {}
        if cid not in members:
            members = rec.get("historical_memberships") or {}
        if cid not in members:
            continue
        pos_list = members[cid].get("positions") or []
        pos = min(pos_list) if pos_list else 10**9
        ordered_rows.append((pos, str(tid), rec))
    ordered_rows.sort(key=lambda row: (row[0], row[1]))

    if not ordered_rows:
        raise ApiError(f"В снимке state.json не найдено треков для плейлиста {cid}.")

    # Resolve best playable track reference for each saved position.
    cached_albums: dict[str, str] = {}
    for pair in (col.get("cached_refs") or []):
        if isinstance(pair, (list, tuple)) and len(pair) >= 2 and pair[0] and pair[1]:
            cached_albums[base_id(pair[0])] = str(pair[1])

    missing_album_ids: list[str] = []
    for _, tid, rec in ordered_rows:
        if rec.get("status") != "present":
            continue
        meta = rec.get("metadata") or {}
        if meta.get("is_upload"):
            continue
        if not cached_albums.get(base_id(tid)) and not meta.get("album_id"):
            missing_album_ids.append(base_id(tid))

    if missing_album_ids:
        unique_missing = list(dict.fromkeys(missing_album_ids))
        for start in range(0, len(unique_missing), 100):
            batch = unique_missing[start : start + 100]
            try:
                fetched = client.get_tracks(batch)
            except Exception:
                break
            for tr_obj in fetched or []:
                if not isinstance(tr_obj, dict) or not tr_obj.get("id"):
                    continue
                albums = [a for a in (tr_obj.get("albums") or []) if isinstance(a, dict) and a.get("id")]
                if albums:
                    cached_albums[base_id(tr_obj["id"])] = str(albums[0]["id"])

    refs_to_add: list[dict] = []
    skipped_unavailable = 0
    for _, tid, rec in ordered_rows:
        led = ledger_tracks.get(tid) or {}
        if rec.get("status") == "present":
            meta = rec.get("metadata") or {}
            alb_id = cached_albums.get(base_id(tid)) or str(meta.get("album_id") or "")
            refs_to_add.append(_track_ref(tid, alb_id))
        elif led.get("copy_track_id"):
            refs_to_add.append(_track_ref(led["copy_track_id"], led.get("copy_album_id", "")))
        else:
            skipped_unavailable += 1

    if not refs_to_add:
        raise ApiError(f"В плейлисте «{title}» нет доступных треков для восстановления.")

    created = client.create_playlist(uid, title, visibility=visibility)
    new_kind = str(created["kind"])
    new_cid = f"{uid}:{new_kind}"
    revision = created.get("revision", 1)

    # Insert in batches of 100 to avoid oversized playlist change payloads.
    inserted = 0
    chunk_size = 100
    for offset in range(0, len(refs_to_add), chunk_size):
        chunk = refs_to_add[offset : offset + chunk_size]
        updated_pl = client.change_playlist(uid, new_kind, revision, [
            {"op": "insert", "at": inserted, "tracks": chunk},
        ])
        revision = updated_pl.get("revision", revision + 1)
        inserted += len(chunk)

    # Update matching playlist_deleted destinations and record recreated playlist in ledger.
    ledger.setdefault("recreated_playlists", {})[cid] = {
        "new_playlist_id": new_cid,
        "title": title,
        "recreated_at": now(),
    }
    for item in (ledger.get("tracks") or {}).values():
        dest = (item.get("destinations") or {}).get(cid)
        if dest and dest.get("status") == "playlist_deleted":
            dest["recreated_playlist_id"] = new_cid
            dest["recreated_at"] = now()
            if item.get("copy_track_id"):
                dest["status"] = "done"
                dest["error"] = ""
    save_ledger(output_dir, ledger)

    notify(f"Плейлист «{title}» пересоздан ({new_cid}): добавлено треков {inserted}, пропущено недоступных {skipped_unavailable}.")
    return {
        "old_playlist_id": cid,
        "new_playlist_id": new_cid,
        "title": title,
        "tracks_added": inserted,
        "skipped_unavailable": skipped_unavailable,
    }
