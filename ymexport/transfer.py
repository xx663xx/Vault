"""Reviewed plans and a durable, conflict-aware migration/rollback journal.

No network calls happen when building a plan. Account writes require a separate
confirmation of the saved plan or rollback journal. Existing playlists and LIKE
ratings are never rewritten. This intentionally cannot restore rating dates.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from contextlib import contextmanager
from pathlib import Path

from .archive import digest, now, validate_snapshot
from .platform_utils import IS_WINDOWS, file_lock
from .transport import ApiError, file_sha256

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
RATINGS = {"LIKE", "DISLIKE", "INDIFFERENT"}


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def build_plan(snapshot, matches, decisions=None):
    snapshot, matches = Path(snapshot), Path(matches)
    checked = validate_snapshot(snapshot)
    if not checked["integrity_ok"]:
        raise ApiError("Поврежден исходный архив.")
    library, results = read_json(snapshot / "library.json"), read_json(matches)
    if results["summary"]["source_queue_sha256"] != file_sha256(snapshot / "search_queue.json"):
        raise ApiError("Подбор относится к другому исходному архиву.")
    choices = decisions or {}
    if choices.get("_source_matches_sha256") and choices["_source_matches_sha256"] != file_sha256(matches):
        raise ApiError("Файл решений относится к другому отчету подбора.")
    selected = choices.get("tracks", {})
    known = {str(e["track_id"]) for e in library["occurrences"]}
    if set(selected) - known:
        raise ApiError("В решениях есть неизвестные исходные треки.")
    mapping, unresolved = {}, []
    proposed = {str(r["source"]["track_id"]): r.get("proposed_video_id") for r in results["items"]}
    for tid in sorted(known):
        choice = selected.get(tid, {})
        vid = choice.get("video_id")
        if choice.get("reviewed") is True and isinstance(vid, str) and VIDEO_ID.fullmatch(vid):
            mapping[tid] = vid
        else:
            unresolved.append({"track_id": tid, "proposed_video_id": proposed.get(tid)})
    playlists, likes = [], []
    for collection in library["collections"]:
        entries = [e for e in library["occurrences"] if e["collection_id"] == collection["id"]]
        vids = [mapping.get(str(e["track_id"])) for e in entries]
        item = {"key": collection["id"], "title": collection["title"], "video_ids": vids,
                "source_positions": [e["source_position"] for e in entries]}
        if collection["type"] == "likes":
            item["title"] = "Яндекс – Мне нравится (исходный порядок)"
            likes = vids
        playlists.append(item)
    counts = {}
    for vid in likes:
        if vid:
            counts[vid] = counts.get(vid, 0) + 1
    collisions = {vid: n for vid, n in counts.items() if n > 1}
    blockers = []
    if unresolved:
        blockers.append("Не все треки проверены и сопоставлены.")
    if not checked["source_summary"]["owned_structure_complete"]:
        blockers.append("Полнота лайков или собственных плейлистов не подтверждена.")
    if not checked["source_summary"]["structure_complete"] and choices.get("acknowledge_source_issues") is not True:
        blockers.append("Нужно подтвердить замечания к полноте сохраненных подборок.")
    chronology = checked["source_summary"].get("chronology", {})
    if chronology.get("observed_direction") != "newest_first":
        blockers.append("Направление порядка лайков требует отдельной проверки.")
    if collisions and choices.get("acknowledge_like_collisions") is not True:
        blockers.append("Несколько исходных лайков указывают на один YouTube ID.")
    for p in playlists:
        if not p["title"] or any(c in p["title"] for c in "<>"):
            blockers.append("Название плейлиста требует исправления перед переносом.")
    return {"schema": 1, "run_id": uuid.uuid4().hex, "created_at": now(),
            "source_library_sha256": file_sha256(snapshot / "library.json"),
            "source_issues": library["issues"], "ready": not blockers, "blockers": blockers,
            "unresolved": unresolved, "like_collisions": collisions, "playlists": playlists,
            "likes_newest_first": list(dict.fromkeys(v for v in likes if v)),
            "policy": {"existing_likes": "preserve", "allow_dislike_changes": choices.get("allow_dislike_changes") is True,
                       "privacy": "PRIVATE"}}


def validate_plan(plan):
    if plan.get("schema") != 1 or plan.get("ready") is not True or plan.get("blockers") or plan.get("unresolved"):
        raise ApiError("План еще не готов. Сначала проверь все совпадения и замечания.")
    if not re.fullmatch(r"[a-f0-9]{32}", plan.get("run_id", "")):
        raise ApiError("Некорректный ID переноса.")
    if plan.get("policy", {}).get("existing_likes") != "preserve" or plan["policy"].get("privacy") != "PRIVATE":
        raise ApiError("Эта версия поддерживает только новые приватные плейлисты без перестановки прежних лайков.")
    ids, keys = set(), set()
    for p in plan["playlists"]:
        if p["key"] in keys or not p["title"] or any(c in p["title"] for c in "<>"):
            raise ApiError("Некорректный список плейлистов.")
        keys.add(p["key"])
        for vid in p["video_ids"]:
            if not isinstance(vid, str) or not VIDEO_ID.fullmatch(vid):
                raise ApiError("Некорректный YouTube ID в плане.")
            ids.add(vid)
    likes = plan["likes_newest_first"]
    if len(set(likes)) != len(likes) or not set(likes) <= ids:
        raise ApiError("Некорректный список лайков.")
    source_likes = next((p["video_ids"] for p in plan["playlists"] if p["key"] == "likes"), None)
    if source_likes is None or likes != list(dict.fromkeys(source_likes)):
        raise ApiError("Порядок лайков расходится с исходным плейлистом.")


def remote(call, *args, **kwargs):
    # Server exceptions can contain credentials or private request URLs.
    try:
        return call(*args, **kwargs)
    except Exception:
        raise ApiError("Запрос YouTube Music не подтвержден. Состояние записано в журнал; автоматического повтора записи нет.") from None


def account(client):
    value = remote(client.get_account_info)
    handle = value.get("channelHandle")
    if not isinstance(handle, str) or not handle:
        raise ApiError("Не удалось надежно определить канал YouTube. Операция остановлена.")
    return {"channel_handle": handle, "account_name": value.get("accountName")}


def inventory(client):
    rows = remote(client.get_library_playlists, limit=None)
    result = []
    for r in rows:
        pid = r.get("playlistId")
        if not isinstance(pid, str) or not pid:
            raise ApiError("Неполный список плейлистов YouTube.")
        result.append({"id": pid, "title": r.get("title"), "owned": r.get("owned") is True})
    if len({r["id"] for r in result}) != len(result):
        raise ApiError("В списке плейлистов повторяются ID.")
    return sorted(result, key=lambda r: r["id"])


def playlist(client, pid):
    value = remote(client.get_playlist, pid, limit=None)
    tracks = value.get("tracks")
    if not isinstance(tracks, list) or value.get("trackCount") != len(tracks):
        raise ApiError("Число треков YouTube не сошлось; изменение остановлено.")
    if any(not isinstance(t.get("videoId"), str) or not t["videoId"] for t in tracks):
        raise ApiError("Есть записи без YouTube ID; автоматическое изменение остановлено.")
    return {"id": pid, "title": value.get("title"), "description": value.get("description") or "",
            "privacy": value.get("privacy"), "owned": value.get("owned") is True,
            "tracks": [{"video_id": t["videoId"], "set_video_id": t.get("setVideoId"),
                        "rating": t.get("likeStatus")} for t in tracks]}


def fingerprint(p):
    return {k: v for k, v in p.items() if k != "tracks"} | {
        "tracks": [{k: v for k, v in t.items() if k != "rating"} for t in p["tracks"]]}


def liked_ids(client):
    # get_playlist LM uses the documented unlimited continuation path.
    ids = [t["video_id"] for t in playlist(client, "LM")["tracks"]]
    if len(set(ids)) != len(ids):
        raise ApiError("Список лайков YouTube содержит повторные ID; нужна проверка.")
    return ids


def durable_json(path, value):
    path = Path(path)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".part")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(value, out, ensure_ascii=False, indent=2)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
        if not IS_WINDOWS:
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temp.unlink(missing_ok=True)


class Migration:
    def __init__(self, client, folder):
        self.client, self.folder = client, Path(folder)
        self.path = self.folder / "journal.json"
        self.state = None

    @contextmanager
    def lock(self):
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            with file_lock(self.folder / ".transfer.lock"):
                if self.path.exists():
                    self.state = read_json(self.path)
                    if self.state["plan_hash"] != digest(self.state["plan"]):
                        raise ApiError("Изменился план в журнале переноса.")
                    validate_plan(self.state["plan"])
                yield
        except BlockingIOError:
            raise ApiError("Этот перенос уже обрабатывается другим процессом.") from None

    def save(self):
        self.state["updated_at"] = now()
        durable_json(self.path, self.state)

    def prepare(self, plan):
        validate_plan(plan)
        with self.lock():
            if self.path.exists():
                raise ApiError("Журнал уже существует. Используй другую папку.")
            identity, likes, lists = account(self.client), liked_ids(self.client), inventory(self.client)
            if identity != account(self.client) or likes != liked_ids(self.client) or lists != inventory(self.client):
                raise ApiError("Аккаунт изменился во время снимка. Повтори подготовку.")
            overlap = [vid for vid in plan["likes_newest_first"] if vid in set(likes)]
            self.state = {"schema": 1, "created_at": now(), "status": "prepared", "plan": plan,
                          "plan_hash": digest(plan), "account": identity,
                          "baseline": {"liked_ids": likes, "playlists": lists},
                          "existing_like_overlap": overlap,
                          "native_like_order_exact": False if overlap else None,
                          "playlists": [], "ratings": [], "pending": None, "events": []}
            self.save()
            return self.summary()

    def token(self, action):
        return digest({"action": action, "journal": self.state})

    def summary(self):
        return {"status": self.state["status"], "created_playlists": len(self.state["playlists"]),
                "changed_ratings": len(self.state["ratings"]),
                "existing_like_overlap": len(self.state["existing_like_overlap"]),
                "native_like_order_exact": self.state["native_like_order_exact"],
                "pending": self.state["pending"], "conflicts": self.state.get("conflicts", []),
                "apply_confirmation": self.token("apply"), "rollback_confirmation": self.token("rollback")}

    def preview(self):
        with self.lock():
            self.require_journal()
            return self.summary()

    def require_journal(self):
        if self.state is None:
            raise ApiError("Нет журнала переноса.")

    def authorize(self, action, confirmation):
        self.require_journal()
        if confirmation != self.token(action):
            raise ApiError("Нужно подтвердить текущий план или журнал кодом из предварительного просмотра.")
        if account(self.client) != self.state["account"]:
            raise ApiError("Подключен другой канал YouTube. Изменения запрещены.")

    def intent(self, action, **fields):
        if self.state["pending"]:
            raise ApiError("Есть неподтвержденная операция. Сначала нужен разбор журнала или откат.")
        self.state["pending"] = {"action": action, **fields}
        self.save()

    def finish(self):
        self.state["events"].append({**self.state["pending"], "verified_at": now()})
        self.state["pending"] = None
        self.save()

    def check_owned(self, item):
        current = playlist(self.client, item["id"])
        source = next((p for p in self.state["plan"]["playlists"] if p["key"] == item["key"]), None)
        if (source is None or not current["owned"] or current["privacy"] != "PRIVATE"
                or current["description"] != self.description(item["key"])
                or current["title"] != source["title"] or fingerprint(current) != item["confirmed"]):
            raise ApiError("Созданный плейлист изменился вне программы. Автоматическая операция остановлена.")
        return current

    def description(self, key):
        return "Перенос из Яндекс Музыки\nymexport:" + self.state["plan"]["run_id"] + ":" + digest(key)[:16]

    def rating(self, video_id):
        # Only playlist.menu.likeButtonRenderer.likeStatus is used here.
        # get_watch_playlist INDIFFERENT can also mean DISLIKE and is forbidden.
        candidates = sorted((p for p in self.state["playlists"] if not p.get("deleted")
                             and video_id in p["video_ids"]), key=lambda p: len(p["video_ids"]))
        available = {p["id"] for p in inventory(self.client)}
        for item in candidates:
            if item["id"] not in available:
                continue
            values = {t["rating"] for t in playlist(self.client, item["id"])["tracks"] if t["video_id"] == video_id}
            if values and len(values) == 1 and next(iter(values)) in RATINGS:
                return next(iter(values))
        raise ApiError("Точную оценку трека прочитать не удалось. Лайк или дизлайк не изменен.")

    def apply(self, confirmation):
        with self.lock():
            self.authorize("apply", confirmation)
            if self.state["status"] != "prepared" or self.state["pending"]:
                raise ApiError("Повторное применение начатого переноса запрещено. Проверь журнал и выполни откат.")
            base = self.state["baseline"]
            if liked_ids(self.client) != base["liked_ids"] or inventory(self.client) != base["playlists"]:
                raise ApiError("YouTube изменился после снимка. Подготовь новый план перед записью.")
            self.state["status"] = "applying"
            self.save()
            for source in self.state["plan"]["playlists"]:
                key = source["key"]
                description = self.description(key)
                self.intent("create", key=key, title=source["title"], description=description)
                pid = remote(self.client.create_playlist, source["title"], description, privacy_status="PRIVATE")
                if not isinstance(pid, str) or not pid or pid in {p["id"] for p in base["playlists"]}:
                    raise ApiError("Создание плейлиста не подтверждено. Не повторяй запрос автоматически.")
                self.state["pending"]["id"] = pid
                self.save()
                current = playlist(self.client, pid)
                if not current["owned"] or current["privacy"] != "PRIVATE" or current["title"] != source["title"] or current["description"] != description or current["tracks"]:
                    raise ApiError("Новый плейлист не соответствует ожидаемому состоянию.")
                item = {"id": pid, "key": key, "video_ids": source["video_ids"], "confirmed": fingerprint(current), "deleted": False}
                self.state["playlists"].append(item)
                self.finish()
                for start in range(0, len(source["video_ids"]), 100):
                    current = self.check_owned(item)
                    batch = source["video_ids"][start:start + 100]
                    expected = [t["video_id"] for t in current["tracks"]] + batch
                    self.intent("append", id=pid, before=item["confirmed"], expected_ids=expected)
                    remote(self.client.add_playlist_items, pid, batch, duplicates=True)
                    after = playlist(self.client, pid)
                    if ({k: v for k, v in fingerprint(after).items() if k != "tracks"} != {k: v for k, v in item["confirmed"].items() if k != "tracks"}
                            or [t["video_id"] for t in after["tracks"]] != expected):
                        raise ApiError("Порядок или число добавленных треков не подтвердились.")
                    item["confirmed"] = fingerprint(after)
                    self.finish()
            # Capture every rating before changing any of them. A dislike conflict
            # therefore stops likes as a group; created playlists can be rolled back.
            baseline_ratings = {vid: self.rating(vid) for vid in self.state["plan"]["likes_newest_first"]}
            self.state["baseline"]["target_ratings"] = baseline_ratings
            self.save()
            baseline_likes = set(base["liked_ids"])
            for vid, status in baseline_ratings.items():
                if (vid in baseline_likes) != (status == "LIKE"):
                    raise ApiError("Оценки изменились после снимка. Лайки не применены.")
            if "DISLIKE" in baseline_ratings.values() and not self.state["plan"]["policy"].get("allow_dislike_changes"):
                raise ApiError("Среди выбранных треков есть прежние дизлайки. Лайки не применены; проверь план.")
            for vid in reversed(self.state["plan"]["likes_newest_first"]):
                before = baseline_ratings[vid]
                if before == "LIKE":
                    continue
                if self.rating(vid) != before:
                    raise ApiError("Оценка изменилась вне программы. Перенос остановлен.")
                self.intent("rate", video_id=vid, before=before, after="LIKE")
                remote(self.client.rate_song, vid, "LIKE")
                if self.rating(vid) != "LIKE":
                    raise ApiError("Постановка лайка не подтверждена.")
                self.state["ratings"].append({"video_id": vid, "before": before, "after": "LIKE", "restored": False})
                self.finish()
            new_likes = [v for v in self.state["plan"]["likes_newest_first"] if v not in baseline_likes]
            if liked_ids(self.client) != new_likes + base["liked_ids"]:
                raise ApiError("Итоговый порядок лайков не подтвердился. Проверь журнал; доступен откат.")
            self.state["native_like_order_exact"] = not self.state["existing_like_overlap"]
            self.state["status"] = "applied"
            self.save()
            return self.summary()

    def recover_playlist_intent(self):
        pending = self.state["pending"]
        if not pending or pending["action"] not in {"create", "append"}:
            return
        if pending["action"] == "create":
            candidates = []
            old_ids = {p["id"] for p in self.state["baseline"]["playlists"]}
            for row in inventory(self.client):
                if row["owned"] and row["id"] not in old_ids and row["title"] == pending["title"]:
                    p = playlist(self.client, row["id"])
                    if p["owned"] and p["description"] == pending["description"] and p["privacy"] == "PRIVATE" and not p["tracks"]:
                        candidates.append(p)
            if len(candidates) != 1 or (pending.get("id") and pending["id"] != candidates[0]["id"]):
                return
            p = candidates[0]
            if not any(item["id"] == p["id"] for item in self.state["playlists"]):
                self.state["playlists"].append({"id": p["id"], "key": pending["key"], "video_ids": [], "confirmed": fingerprint(p), "deleted": False})
            self.finish()
        else:
            item = next(p for p in self.state["playlists"] if p["id"] == pending["id"])
            current = fingerprint(playlist(self.client, item["id"]))
            fields = lambda p: {k: v for k, v in p.items() if k != "tracks"}
            if current == pending["before"] or (fields(current) == fields(pending["before"]) and [t["video_id"] for t in current["tracks"]] == pending["expected_ids"]):
                item["confirmed"] = current
                self.finish()

    def rollback(self, confirmation):
        with self.lock():
            self.authorize("rollback", confirmation)
            if self.state["status"] == "rolled_back":
                return self.summary()
            self.recover_playlist_intent()
            self.state["status"] = "rolling_back"
            conflicts = []
            if self.state["pending"]:
                conflicts.append({"operation": self.state["pending"], "reason": "Исход неподтвержденной операции требует ручной проверки; повтор записи запрещен."})
                self.state["conflicts"] = conflicts
                self.state["status"] = "rollback_conflicts"
                self.save()
                return self.summary()
            self.save()
            for item in reversed(self.state["ratings"]):
                if item["restored"]:
                    continue
                try:
                    if (item["video_id"] in self.state["baseline"]["liked_ids"]
                            or item["video_id"] not in self.state["plan"]["likes_newest_first"]
                            or item["before"] not in {"INDIFFERENT", "DISLIKE"}
                            or item["after"] != "LIKE"
                            or self.state["baseline"].get("target_ratings", {}).get(item["video_id"]) != item["before"]):
                        raise ApiError("Запись об исходной оценке не прошла проверку.")
                    current = self.rating(item["video_id"])
                    if current != item["after"]:
                        conflicts.append({"video_id": item["video_id"], "reason": "Оценка изменена после переноса; оставлена без изменений."})
                        continue
                    self.intent("restore_rating", video_id=item["video_id"], before=item["after"], after=item["before"])
                    remote(self.client.rate_song, item["video_id"], item["before"])
                    if self.rating(item["video_id"]) != item["before"]:
                        raise ApiError("Восстановление оценки не подтверждено.")
                    item["restored"] = True
                    self.finish()
                except ApiError:
                    if self.state["pending"]:
                        raise
                    conflicts.append({"video_id": item["video_id"], "reason": "Точную текущую оценку прочитать не удалось; оставлена без изменений."})
            # Preserve rating evidence while unresolved ratings still need it.
            if not conflicts:
                for item in reversed(self.state["playlists"]):
                    if item["deleted"]:
                        continue
                    try:
                        current_ids = {p["id"] for p in inventory(self.client)}
                        if item["id"] not in current_ids:
                            conflicts.append({"playlist_id": item["id"], "reason": "Плейлист отсутствует в библиотеке; удаление не выполнялось."})
                            continue
                        self.check_owned(item)
                        if item["id"] in {p["id"] for p in self.state["baseline"]["playlists"]}:
                            raise ApiError("Это исходный плейлист.")
                        self.intent("delete_created_playlist", id=item["id"])
                        remote(self.client.delete_playlist, item["id"])
                        if item["id"] in {p["id"] for p in inventory(self.client)}:
                            raise ApiError("Удаление плейлиста не подтверждено.")
                        item["deleted"] = True
                        self.finish()
                    except ApiError:
                        if self.state["pending"]:
                            raise
                        conflicts.append({"playlist_id": item["id"], "reason": "Плейлист изменен или недоступен; удаление не выполнялось."})
            self.state["conflicts"] = conflicts
            self.state["native_like_order_exact"] = None
            self.state["status"] = "rollback_conflicts" if conflicts else "rolled_back"
            if not conflicts:
                self.state["baseline_likes_preserved"] = [v for v in liked_ids(self.client) if v in set(self.state["baseline"]["liked_ids"])] == self.state["baseline"]["liked_ids"]
                if not self.state["baseline_likes_preserved"]:
                    self.state["status"] = "rollback_conflicts"
                    self.state["conflicts"] = [{"reason": "Исходные лайки изменились вне переноса; требуется проверка."}]
            self.save()
            return self.summary()
