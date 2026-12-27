from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from threading import Lock

from . import __version__
from .archive import digest, now, write_outputs
from .transport import ApiError, download_upload, file_sha256, segment


def track_identity(ref):
    if not isinstance(ref, dict):
        return "", ""
    nested = ref.get("track") if isinstance(ref.get("track"), dict) else {}
    tid = ref.get("id", nested.get("id", ""))
    album = ref.get("albumId", "")
    if album in (None, ""):
        albums = nested.get("albums", ref.get("albums", []))
        if albums and isinstance(albums[0], dict):
            album = albums[0].get("id", "")
    return str(tid) if tid is not None else "", str(album) if album is not None else ""


def request_id(tid, album):
    return tid + ":" + album if album and ":" not in tid else tid


def base_id(tid):
    return str(tid).split(":", 1)[0]


def is_upload(track):
    # OWN means the service's catalog on observed live responses, not the user's file.
    return (track.get("trackSource") == "UGC"
            or bool(track.get("filename") or track.get("userInfo") or track.get("ugcArtistName")))


def artist_names(value):
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [x["name"] if isinstance(x, dict) else str(x) for x in value if x and (not isinstance(x, dict) or x.get("name"))]
    return []


def identify_metadata(candidates):
    """Fill missing fields only from responses for the same source track ID."""
    fields = {"title": "", "artists": [], "album": "", "year": "", "duration_ms": None,
              "version": "", "isrc": "", "filename": "", "album_cover_uri": "", "is_upload": False}
    provenance = {}
    upload_owners = set()
    for origin, track in candidates:
        meta = track.get("metaData") or {}
        if not isinstance(meta, dict):
            meta = {}
        albums = track.get("albums") or []
        first = albums[0] if albums and isinstance(albums[0], dict) else {}
        values = {
            "title": track.get("title") or meta.get("title") or "",
            "artists": artist_names(track.get("artists")) or artist_names(track.get("ugcArtistName")) or artist_names(meta.get("artist")) or artist_names(meta.get("artists")),
            "album": first.get("title") or meta.get("album") or "",
            "year": first.get("year") or meta.get("year") or "",
            "duration_ms": track.get("durationMs") or meta.get("durationMs"),
            "version": track.get("version") or "", "isrc": track.get("isrc") or "",
            "album_cover_uri": first.get("coverUri") or "",
            "filename": track.get("filename") or "",
        }
        fields["is_upload"] |= is_upload(track)
        user = track.get("userInfo")
        if isinstance(user, dict) and user.get("uid") is not None:
            upload_owners.add(str(user["uid"]))
        for key, value in values.items():
            if not fields[key] and value:
                fields[key] = value
                provenance[key] = origin
    fields["provenance"] = provenance
    fields["upload_owner_uids"] = sorted(upload_owners)
    fields["metadata_status"] = "identified" if fields["title"] and fields["artists"] else "partial" if fields["title"] or fields["artists"] else "id_only"
    return fields


def search_input(metadata):
    title = metadata.get("title") or ""
    origin = "title"
    if not title.strip():
        title = metadata.get("filename") or ""
        origin = "filename"
    title = re.sub(r"\.(?:mp3|wav|flac|m4a|aac|ogg|wma)$", "", title, flags=re.IGNORECASE).strip()
    unknown = {"unknown", "unknown artist", "неизвестный исполнитель", "неизвестен", "неизвестный", "<unknown>"}
    artists = [a for a in metadata.get("artists", []) if a.strip().casefold() not in unknown]
    query = " ".join([*artists, title]).strip() if title else ""
    return {"transfer_method": "catalog_search", "search_query": re.sub(r"\s+", " ", query),
            "search_query_source": origin if title else "missing", "search_artist_known": bool(artists)}


def playlist_identity(value, default_owner=None):
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("playlist"), dict):
        value = value["playlist"]
    owner = value.get("owner") or {}
    uid = owner.get("uid") if isinstance(owner, dict) else None
    uid = uid or value.get("uid") or value.get("ownerUid") or default_owner
    kind = value.get("kind")
    if uid is None or kind is None:
        return None
    return str(uid), str(kind)


def refs_signature(refs):
    # Embedded album artwork/statistics may change without changing membership.
    stable = []
    for ref in refs:
        if not isinstance(ref, dict):
            stable.append(ref)
            continue
        nested = ref.get("track") if isinstance(ref.get("track"), dict) else {}
        stable.append({"id": str(ref.get("id", nested.get("id", ""))),
                       "albumId": ref.get("albumId"), "timestamp": ref.get("timestamp"),
                       "originalIndex": ref.get("originalIndex")})
    return digest(stable)


def chronology(refs):
    times = []
    missing = 0
    for ref in refs:
        raw = ref.get("timestamp") if isinstance(ref, dict) else None
        try:
            date = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if date.tzinfo is None:
                raise ValueError()
            times.append(date.timestamp())
        except (ValueError, TypeError, AttributeError, OverflowError):
            missing += 1
    if len(times) < 2:
        direction = "unknown"
    elif all(a == b for a, b in zip(times, times[1:])):
        direction = "all_equal"
    elif all(a >= b for a, b in zip(times, times[1:])):
        direction = "newest_first"
    elif all(a <= b for a, b in zip(times, times[1:])):
        direction = "oldest_first"
    else:
        direction = "mixed"
    return {"observed_direction": direction, "missing_or_invalid_timestamps": missing,
            "timestamp_semantics": "unverified_source_timestamp", "source_sequence_preserved": True}


class Exporter:
    def __init__(
        self,
        api,
        snapshot,
        notify=print,
        include_audio=False,
        extra_playlists=None,
        audio_workers=3,
        *,
        fast_monitor=False,
        known_tracks=None,
        known_collections=None,
        read_workers=4,
    ):
        self.api = api
        self.snapshot = snapshot
        self.notify = notify
        self.include_audio = include_audio
        self.audio_workers = audio_workers
        self.fast_monitor = fast_monitor
        self.known_tracks = known_tracks or {}
        self.known_collections = {
            str(c.get("id")): c for c in (known_collections or []) if isinstance(c, dict) and c.get("id")
        }
        self.read_workers = max(1, int(read_workers))
        self.extra = extra_playlists or []
        self.issues = []
        self.collections = []
        self.entries = []
        self.candidates = {}
        self.saved_playlist_specs = {}
        self._lock = Lock()

    def issue(self, kind, context, message, blocking=False):
        with self._lock:
            self.issues.append({"type": kind, "context": context, "message": message, "blocking": blocking})

    def read(self, key, path, data=None, fresh=False):
        try:
            result = self.snapshot.request(self.api, key, path, data, fresh)["result"]
        except ApiError as exc:
            if exc.status == 401:
                raise
            self.issue("request_failed", key, str(exc), blocking=key.startswith(("likes", "playlists", "saved", "playlist:")))
            return None
        return result

    def add_candidates(self, tid, origin, track):
        if isinstance(track, dict) and (not track.get("id") or base_id(track["id"]) == base_id(tid)):
            with self._lock:
                self.candidates.setdefault(base_id(tid), []).append((origin, track))

    def collection(self, cid, title, refs, spec, collection_type="playlist"):
        collection = {"id": cid, "title": title, "type": collection_type, "source_count": len(refs), **spec}
        self.collections.append(collection)
        for position, ref in enumerate(refs, 1):
            tid, album = track_identity(ref)
            if not tid:
                self.issue("missing_id", cid + ":" + str(position), "У исходной записи отсутствует ID.", True)
            nested = ref.get("track") if isinstance(ref, dict) and isinstance(ref.get("track"), dict) else ref
            if isinstance(nested, dict) and tid:
                self.add_candidates(tid, f"{cid}:{position}", nested)
            unavailable = isinstance(nested, dict) and (bool(nested.get("error")) or nested.get("available") is False)
            if isinstance(ref, dict):
                unavailable |= bool(ref.get("error")) or ref.get("available") is False
            self.entries.append({"collection_id": cid, "source_position": position, "track_id": tid,
                                 "album_id": album, "timestamp_raw": ref.get("timestamp") if isinstance(ref, dict) else None,
                                 "original_index": ref.get("originalIndex") if isinstance(ref, dict) else None,
                                 "source_unavailable": bool(unavailable), "source_ref": ref})
        return collection

    def run(self):
        started = now()
        account = self.api.result("/account/status")
        uid = str((account.get("account") or {}).get("uid", ""))
        if not uid:
            raise ApiError("Не удалось получить ID аккаунта.")
        existing_account = self.snapshot.load("account.json") if hasattr(self.snapshot, "load") else None
        if existing_account is None and getattr(self.snapshot, "path", None) is not None:
            identity_file = self.snapshot.path / "account.json"
            if identity_file.exists():
                existing_account = json.loads(identity_file.read_text(encoding="utf-8"))
        if isinstance(existing_account, dict) and existing_account.get("uid") != uid:
            raise ApiError("Этот снимок принадлежит другому аккаунту. Начни новый экспорт.")
        self.snapshot.save("account.json", {"uid": uid})
        self.notify("Читаю лайки и списки плейлистов...")
        user = "/users/" + segment(uid)
        likes = self.read("likes:start", user + "/likes/tracks")
        library = likes.get("library") if isinstance(likes, dict) else None
        refs = library.get("tracks") if isinstance(library, dict) else None
        if not isinstance(refs, list):
            self.issue("invalid_likes", "likes", "Не получен исходный список лайков.", True)
            refs = []
        liked_collection = self.collection("likes", "Мне нравится", refs, {"revision": library.get("revision") if isinstance(library, dict) else None}, "likes")
        liked_collection["chronology"] = chronology(refs)
        if isinstance(library, dict):
            self.check_pagination(library, "likes", len(refs))
        owned = self.read("playlists:start", user + "/playlists/list")
        saved = self.read("saved:start", user + "/likes/playlists")
        specs = {}
        inventory_meta: dict[tuple[str, str], dict] = {}
        for origin, values in (("owned", owned), ("saved", saved)):
            if not isinstance(values, list):
                self.issue("invalid_inventory", origin, "Не получен полный список плейлистов.", True)
                continue
            for item in values:
                identity = playlist_identity(item, uid if origin == "owned" else None)
                if identity is None:
                    self.issue("unknown_playlist", origin, "Не удалось определить владельца и ID плейлиста.", True)
                    continue
                specs.setdefault(identity, []).append(origin)
                raw_pl = item.get("playlist", item) if isinstance(item, dict) else {}
                if isinstance(raw_pl, dict):
                    inventory_meta.setdefault(identity, raw_pl)
        for uid_extra, kind in self.extra:
            specs.setdefault((str(uid_extra), str(kind)), []).append("manual")
        self.saved_playlist_specs = specs
        spec_items = list(specs.items())

        # In fast_monitor mode, reuse saved playlist track references if revision & trackCount are unchanged.
        reused_playlists: dict[str, dict] = {}
        to_fetch_items = []
        for item in spec_items:
            (owner, kind), origins = item
            cid = owner + ":" + kind
            inv = inventory_meta.get((owner, kind)) or {}
            prev_col = self.known_collections.get(cid)
            if (
                self.fast_monitor
                and prev_col
                and not prev_col.get("read_failed")
                and isinstance(prev_col.get("cached_refs"), list)
                and inv.get("revision") is not None
                and prev_col.get("revision") == inv.get("revision")
                and inv.get("trackCount") is not None
                and prev_col.get("declared_count") == inv.get("trackCount")
                and len(prev_col["cached_refs"]) == int(inv.get("trackCount"))
            ):
                reused_refs = [
                    {"id": pair[0], **({"albumId": pair[1]} if len(pair) > 1 and pair[1] else {})}
                    for pair in prev_col["cached_refs"]
                    if isinstance(pair, (list, tuple)) and pair and pair[0]
                ]
                if len(reused_refs) == int(inv.get("trackCount")):
                    reused_playlists[cid] = {
                        "title": inv.get("title") or prev_col.get("title") or cid,
                        "revision": inv.get("revision"),
                        "trackCount": inv.get("trackCount"),
                        "description": inv.get("description", prev_col.get("description")),
                        "visibility": inv.get("visibility", prev_col.get("visibility")),
                        "tracks": reused_refs,
                    }
                    continue
            to_fetch_items.append(item)

        fetched_playlists = {}
        if self.fast_monitor and self.read_workers > 1 and len(to_fetch_items) > 1:
            self.notify(f"Читаю {len(to_fetch_items)} плейлистов в {self.read_workers} потока...")
            def _fetch_pl(item):
                (owner, kind), _ = item
                cid = owner + ":" + kind
                path = "/users/" + segment(owner) + "/playlists/" + segment(kind)
                return cid, self.read("playlist:" + cid + ":start", path)
            with ThreadPoolExecutor(max_workers=self.read_workers) as pool:
                for cid, playlist in pool.map(_fetch_pl, to_fetch_items):
                    fetched_playlists[cid] = playlist
        for (owner, kind), origins in spec_items:
            cid = owner + ":" + kind
            if cid in reused_playlists:
                playlist = reused_playlists[cid]
            elif cid in fetched_playlists:
                playlist = fetched_playlists[cid]
            else:
                self.notify(f"Читаю плейлист {cid}...")
                path = "/users/" + segment(owner) + "/playlists/" + segment(kind)
                playlist = self.read("playlist:" + cid + ":start", path)
            if not isinstance(playlist, dict):
                self.issue("playlist_missing", cid, "Не удалось прочитать плейлист.", True)
                self.collection(cid, cid, [], {"owner_uid": owner, "kind": kind, "origins": origins, "read_failed": True})
                continue
            items = playlist.get("tracks")
            if not isinstance(items, list):
                self.issue("playlist_tracks_missing", cid, "В ответе отсутствует список записей плейлиста.", True)
                items = []
            self.check_pagination(playlist, cid, len(items))
            extra_spec = {
                "owner_uid": owner, "kind": kind, "origins": origins,
                "revision": playlist.get("revision"), "declared_count": playlist.get("trackCount"),
                "description": playlist.get("description"), "visibility": playlist.get("visibility"),
                "source_playlist": {k: v for k, v in playlist.items() if k != "tracks"},
            }
            if self.fast_monitor:
                extra_spec["cached_refs"] = [list(track_identity(ref)) for ref in items]
            collection = self.collection(cid, playlist.get("title") or cid, items, extra_spec)
            if collection["declared_count"] is None or collection["declared_count"] != len(items):
                self.issue("count_mismatch", cid, "Число полученных записей не подтверждено счетчиком плейлиста.", True)

        # Preserve references before fetching any optional metadata.
        self.snapshot.save("references.json", {"collections": self.collections, "occurrences": self.entries})
        # In fast_monitor mode, reuse known metadata for healthy personal UGC uploads to skip redundant batches.
        skip_ugc_ids = set()
        if self.fast_monitor and self.known_tracks:
            for e in self.entries:
                tid = base_id(e["track_id"])
                if not tid or e["source_unavailable"] or tid in skip_ugc_ids:
                    continue
                known = self.known_tracks.get(tid)
                kmeta = (known or {}).get("metadata") or {}
                if known and known.get("status") == "present" and kmeta.get("is_upload") and (kmeta.get("title") or kmeta.get("filename")):
                    skip_ugc_ids.add(tid)
                    has_album_info = bool(kmeta.get("album") or kmeta.get("album_cover_uri") or kmeta.get("year"))
                    self.add_candidates(tid, "known_ugc_cache", {
                        "id": tid,
                        "title": kmeta.get("title", ""),
                        "artists": [{"name": a} for a in (kmeta.get("artists") or [])],
                        "albums": [{
                            "title": kmeta.get("album", ""),
                            "year": kmeta.get("year", ""),
                            "coverUri": kmeta.get("album_cover_uri", ""),
                        }] if has_album_info else [],
                        "durationMs": kmeta.get("duration_ms"),
                        "version": kmeta.get("version", ""),
                        "isrc": kmeta.get("isrc", ""),
                        "filename": kmeta.get("filename", ""),
                        "trackSource": "UGC",
                        "available": True,
                        "userInfo": {"uid": (kmeta.get("upload_owner_uids") or [uid])[0]},
                    })

        unique = list(dict.fromkeys(
            request_id(e["track_id"], e["album_id"])
            for e in self.entries if e["track_id"] and base_id(e["track_id"]) not in skip_ugc_ids
        ))
        batch_size = 240 if self.fast_monitor else 100
        batches = [unique[start:start + batch_size] for start in range(0, len(unique), batch_size)]

        def _fetch_batch(batch):
            key = "tracks:batch:" + digest(batch)[:24]
            result = self.read(key, "/tracks", {"track-ids": ",".join(batch)})
            return key, batch, result

        if self.fast_monitor and self.read_workers > 1 and len(batches) > 1:
            self.notify(f"Метаданные: {len(unique)} треков ({len(batches)} пакетов в {self.read_workers} потока)...")
            with ThreadPoolExecutor(max_workers=self.read_workers) as pool:
                batch_results = list(pool.map(_fetch_batch, batches))
        else:
            batch_results = []
            done_count = 0
            for batch in batches:
                done_count += len(batch)
                self.notify(f"Метаданные: {done_count} из {len(unique)}...")
                batch_results.append(_fetch_batch(batch))

        for key, batch, result in batch_results:
            requested = {base_id(x) for x in batch}
            if not isinstance(result, list):
                self.issue("batch_missing", key, "Партия метаданных не получена; исходные записи сохранены.")
                continue
            for track in result:
                if not isinstance(track, dict) or "id" not in track or base_id(track["id"]) not in requested:
                    self.issue("unexpected_track", key, "Получена запись, не соответствующая запрошенным ID.")
                    continue
                self.add_candidates(str(track["id"]), key, track)

        unavailable_ids = {base_id(e["track_id"]) for e in self.entries if e["source_unavailable"]}
        unique_ids = list(dict.fromkeys(e["track_id"] for e in self.entries if e["track_id"]))
        single_ids = []
        for tid in unique_ids:
            bid = base_id(tid)
            candidates = self.candidates.get(bid, [])
            metadata = identify_metadata(candidates)
            if bid not in unavailable_ids and (
                metadata["metadata_status"] == "identified"
                or (metadata["is_upload"] and bool(candidates))
            ):
                continue
            if self.fast_monitor and bid in unavailable_ids and candidates:
                known = self.known_tracks.get(bid)
                if (
                    isinstance(known, dict)
                    and known.get("status") == "unavailable"
                    and (known.get("metadata") or {}).get("metadata_status") == "identified"
                ):
                    continue
            single_ids.append(tid)

        if single_ids:
            def _fetch_single(tid):
                origin = "tracks:single:" + tid
                return tid, origin, self.read(origin, "/tracks/" + segment(tid))

            if self.fast_monitor and self.read_workers > 1 and len(single_ids) > 1:
                self.notify(f"Проверяю сведения {len(single_ids)} проблемных записей в {self.read_workers} потока...")
                with ThreadPoolExecutor(max_workers=self.read_workers) as pool:
                    single_results = list(pool.map(_fetch_single, single_ids))
            else:
                single_results = []
                for tid in single_ids:
                    self.notify(f"Проверяю сведения проблемной записи {tid}...")
                    single_results.append(_fetch_single(tid))
            for tid, origin, result in single_results:
                if isinstance(result, list):
                    for track in result:
                        self.add_candidates(tid, origin, track)
        for entry in self.entries:
            candidates = self.candidates.get(base_id(entry["track_id"]), [])
            metadata = identify_metadata(candidates)
            original = entry["source_ref"]
            nested = original.get("track", original) if isinstance(original, dict) else {}
            previous = identify_metadata([("source", nested)] if isinstance(nested, dict) else [])
            entry.update(metadata)
            entry.update(search_input(metadata))
            entry["metadata_enriched"] = previous["metadata_status"] != "identified" and metadata["metadata_status"] == "identified"
            entry["source_unavailable"] |= any(t.get("available") is False or bool(t.get("error")) for _, t in candidates)
            entry["metadata_recovered"] = entry["source_unavailable"] and entry["metadata_enriched"]
            entry["audio"] = {"status": "not_requested" if entry["is_upload"] else "not_applicable"}

        audio_by_id = {}
        if self.include_audio:
            upload_ids = []
            for entry in self.entries:
                tid = entry["track_id"]
                if not entry["is_upload"] or not tid:
                    continue
                if uid not in entry["upload_owner_uids"]:
                    entry["audio"] = {"status": "ownership_not_confirmed", "reason": "Источник не подтвердил, что файл загружен текущим пользователем."}
                    continue
                upload_ids.append(tid)
            upload_ids = list(dict.fromkeys(upload_ids))
            pool = ThreadPoolExecutor(max_workers=self.audio_workers)
            futures = {pool.submit(self.save_upload, tid): tid for tid in upload_ids}
            self.notify(f"Сохранение личных файлов: всего {len(upload_ids)}, одновременно до {self.audio_workers}.")
            try:
                for completed, future in enumerate(as_completed(futures), 1):
                    audio_by_id[futures[future]] = future.result()
                    if completed == 1 or completed % 10 == 0 or completed == len(upload_ids):
                        good = sum(a["status"] == "downloaded" for a in audio_by_id.values())
                        self.notify(f"Личные файлы: проверено {completed}/{len(upload_ids)}, сохранено {good}.")
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
            for entry in self.entries:
                if entry["track_id"] in audio_by_id:
                    entry["audio"] = audio_by_id[entry["track_id"]]

        self.notify("Проверяю, не изменилась ли медиатека во время экспорта...")
        final_likes = self.read("likes:end", user + "/likes/tracks", fresh=True)
        final_library = final_likes.get("library") if isinstance(final_likes, dict) else None
        if (not isinstance(final_library, dict) or not isinstance(final_library.get("tracks"), list)
                or refs_signature(refs) != refs_signature(final_library["tracks"])
                or liked_collection["revision"] != final_library.get("revision")):
            self.issue("source_changed", "likes", "Лайки изменились или итоговая сверка не выполнена.", True)
        unchanged_inventories = True
        for origin, old, route in (("playlists", owned, "/playlists/list"), ("saved", saved, "/likes/playlists")):
            final = self.read(origin + ":end", user + route, fresh=True)
            def inventory(values):
                if not isinstance(values, list):
                    return None
                stable = []
                for item in values:
                    value = item.get("playlist", item) if isinstance(item, dict) else {}
                    stable.append(digest({"identity": playlist_identity(item, uid if origin == "playlists" else None),
                                          "fields": {k: value.get(k) for k in ("title", "revision", "trackCount", "modified", "visibility")}}))
                return sorted(stable)
            if final is None or inventory(old) != inventory(final):
                unchanged_inventories = False
                self.issue("source_changed", origin, "Список плейлистов изменился или итоговая сверка не выполнена.", True)
        # In fast_monitor mode, if every playlist's revision/trackCount/modified in inventories stayed identical,
        # skip re-fetching all 24 full playlist bodies a second time.
        if not (self.fast_monitor and unchanged_inventories and not self.extra):
            for collection in self.collections:
                if collection["type"] == "likes" or collection.get("read_failed"):
                    continue
                cid = collection["id"]
                final = self.read("playlist:" + cid + ":end", "/users/" + segment(collection["owner_uid"]) + "/playlists/" + segment(collection["kind"]), fresh=True)
                original = [e["source_ref"] for e in self.entries if e["collection_id"] == cid]
                if not isinstance(final, dict) or not isinstance(final.get("tracks"), list):
                    self.issue("source_changed", cid, "Плейлист изменился или итоговая сверка не выполнена.", True)
                    continue
                refs_match = (
                    [track_identity(r) for r in original] == [track_identity(r) for r in final["tracks"]]
                    if cid in reused_playlists
                    else refs_signature(original) == refs_signature(final["tracks"])
                )
                if (not refs_match
                        or collection.get("revision") != final.get("revision")
                        or collection.get("declared_count") != final.get("trackCount")):
                    self.issue("source_changed", cid, "Плейлист изменился или итоговая сверка не выполнена.", True)

        summary = {
            "structure_complete": not any(i["blocking"] for i in self.issues),
            "owned_structure_complete": not any(i["blocking"] and i["context"] not in {
                c["id"] for c in self.collections if c.get("owner_uid") != uid and c["type"] == "playlist"
            } for i in self.issues),
            "liked_occurrences": len(refs), "playlists": len(self.collections) - 1,
            "occurrences": len(self.entries), "unique_track_ids": len({e["track_id"] for e in self.entries if e["track_id"]}),
            "unavailable_occurrences": sum(e["source_unavailable"] for e in self.entries),
            "unidentified_occurrences": sum(e["metadata_status"] != "identified" for e in self.entries),
            "recovered_metadata_occurrences": sum(e["metadata_recovered"] for e in self.entries),
            "upload_occurrences": sum(e["is_upload"] for e in self.entries),
            "unique_upload_ids": len({e["track_id"] for e in self.entries if e["is_upload"] and e["track_id"]}),
            "downloaded_upload_files": sum(a["status"] == "downloaded" for a in audio_by_id.values()),
            "catalog_search_items": len({e["track_id"] for e in self.entries if e["track_id"] and e["search_query"]}),
            "metadata_request_errors": sum(i["type"] in ("request_failed", "batch_missing") and not i["blocking"] for i in self.issues),
            "chronology": liked_collection["chronology"], "account_writes": 0,
            "completeness_scope": "References returned by the recorded owned/saved/manual playlist inventories; not proof of deleted history or UI-only collections.",
        }
        result = {"format_version": 1, "exporter_version": __version__, "started_at": started, "finished_at": now(),
                  "account_uid": uid, "collections": self.collections, "occurrences": self.entries,
                  "summary": summary, "issues": self.issues}
        if not self.fast_monitor:
            write_outputs(self.snapshot, result)
        return result

    def check_pagination(self, value, context, received):
        pager = value.get("pager") or {}
        has_next = any(value.get(k) for k in ("next", "nextPage", "continuation", "continuations"))
        total = pager.get("total") if isinstance(pager, dict) else None
        if has_next or isinstance(total, int) and total > received:
            declared = value.get("trackCount")
            if not has_next and declared == received:
                self.issue("source_count_disagreement", context,
                           f"В списке и trackCount {received} записей, но pager.total равен {total}. Полнота этой подборки не подтверждена.", True)
            else:
                self.issue("pagination_detected", context, "Ответ указывает на продолжение списка. Нужна проверка полного чтения.", True)

    def save_upload(self, tid):
        key = digest(tid)[:24]
        record = self.snapshot.path / "audio" / (key + ".json")
        old = json.loads(record.read_text(encoding="utf-8")) if record.exists() else None
        if old and old.get("status") == "downloaded":
            file = self.snapshot.path / "audio" / old["path"]
            if not file.exists() or file_sha256(file) != old["sha256"]:
                raise ApiError("Изменен ранее сохраненный личный аудиофайл.")
            return old
        try:
            result = download_upload(self.api, tid, self.snapshot.path / "audio" / key)
        except ApiError as exc:
            if exc.status == 401:
                raise
            result = {"status": "not_obtained", "reason": str(exc)}
        self.snapshot.save("audio/" + key + ".json", result)
        return result
