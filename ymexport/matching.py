"""Candidate search only. This module cannot like songs or modify playlists."""
from __future__ import annotations

import html
import json
import re
import time
import unicodedata
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from difflib import SequenceMatcher
from pathlib import Path
from threading import Event, Lock, local

from .archive import digest, now, validate_snapshot
from .transport import ApiError, dump_json, file_sha256, private_write, scrub

VERSION_WORDS = {
    "type_beat": r"\btype\s+beat\b",
    "remix": r"\b(remix|ремикс|bootleg|mashup)\b",
    "live": r"\b(live|concert|концерт|концертная)\b",
    "cover": r"\b(cover|кавер|tribute)\b",
    "instrumental": r"\b(instrumental|инструментал)\b",
    "karaoke": r"\b(karaoke|караоке)\b",
    "acoustic": r"\b(acoustic|акустическая|акустика)\b",
    "remaster": r"\b(remaster\w*|ремастер\w*)\b",
    "radio_edit": r"\bradio\s+(edit|mix|version)\b",
    "extended": r"\bextended\b",
    "sped_up": r"\b(sped\s*up|speed\s*up|nightcore)\b",
    "slowed": r"\b(slowed|slowed\s+down)\b",
}


def normalize(value):
    value = unicodedata.normalize("NFKD", str(value or "")).casefold().replace("ё", "е")
    value = "".join(c for c in value if not unicodedata.combining(c))
    value = value.replace("&", " and ")
    return " ".join(re.findall(r"[^\W_]+", value, re.UNICODE))


def similarity(a, b):
    a, b = normalize(a), normalize(b)
    if not a or not b:
        return 0.0
    ordered = SequenceMatcher(None, a, b).ratio()
    words = SequenceMatcher(None, " ".join(sorted(a.split())), " ".join(sorted(b.split()))).ratio()
    return max(ordered, words)


def version_flags(title, version=""):
    title = str(title or "")
    fragments = re.findall(r"\([^)]*\)|\[[^]]*\]", title)
    if re.search(r'\btype\s+beat\b', title, re.I):
        fragments.append('type beat')
    fragments += re.findall(r"\s[-–]\s(.+)$", title)
    if re.search(r"\b(remix|bootleg|mashup|instrumental|karaoke|acoustic|live|extended|sped\s+up|slowed|remaster\w*)(?:\s+\d{4})?$", title, re.I):
        fragments.append(title)
    text = normalize(" ".join([*fragments, str(version or "")]))
    return {name for name, pattern in VERSION_WORDS.items() if re.search(pattern, text)}


def title_core(title, version=""):
    text = str(title or "")
    # Ignore feature formatting, but keep distinguishing version information separately.
    text = re.sub(r"[\[(]\s*(?:feat\.?|ft\.?|featuring)\s+[^\])]+[\])]", "", text, flags=re.I)
    def group(match):
        return " " if version_flags(match.group()) or re.search(r"original\s+(mix|version)", match.group(), re.I) else match.group()
    text = re.sub(r"\([^)]*\)|\[[^]]*\]", group, text)
    if version:
        text = re.sub(re.escape(str(version)), " ", text, flags=re.I)
    text = re.sub(r"\b(?:official\s+audio|official\s+music\s+video|official\s+video|lyrics\s+video)\b", " ", text, flags=re.I)
    return normalize(text)


def names(candidate):
    return [a.get("name", "") for a in candidate.get("artists", []) if isinstance(a, dict) and a.get("name")]


def duration(candidate):
    if isinstance(candidate.get("duration_seconds"), (int, float)):
        return float(candidate["duration_seconds"])
    value = candidate.get("duration")
    if isinstance(value, str) and re.fullmatch(r"\d+(?::\d{2}){1,2}", value):
        seconds = 0
        for part in value.split(":"):
            seconds = seconds * 60 + int(part)
        return float(seconds)
    return None


def remix_description(title, version=""):
    if version and "remix" in version_flags("", version):
        return normalize(version)
    for group in re.findall(r"\([^)]*\)|\[[^]]*\]", str(title or "")):
        if "remix" in version_flags(group):
            return normalize(group)
    return ""


def score_candidate(source, candidate, search_filter="songs"):
    stitle = title_core(source.get("title") or source.get("filename"), source.get("version"))
    ctitle = title_core(candidate.get("title"))
    title_score = similarity(stitle, ctitle)
    source_artists = source.get("artists") or []
    target_artists = names(candidate)
    artist_score = sum(max((similarity(a, b) for b in target_artists), default=0) for a in source_artists) / len(source_artists) if source_artists else 0
    source_duration = source.get("duration_ms")
    source_duration = source_duration / 1000 if isinstance(source_duration, (int, float)) and source_duration > 0 else None
    target_duration = duration(candidate)
    delta = abs(source_duration - target_duration) if source_duration is not None and target_duration is not None else None
    duration_score = max(0, 1 - delta / max(15, source_duration * .08)) if delta is not None else 0
    album = candidate.get("album") or {}
    album_score = similarity(source.get("album"), album.get("name") if isinstance(album, dict) else album)
    reasons = []
    conflicts = []
    sflags = version_flags(source.get("title"), source.get("version"))
    cflags = version_flags(candidate.get("title"))
    if sflags != cflags:
        conflicts.append("Различаются признаки версии: " + ", ".join(sorted(sflags ^ cflags)))
    sr = remix_description(source.get("title"), source.get("version"))
    cr = remix_description(candidate.get("title"))
    if sr and sr != cr:
        conflicts.append("Не совпадает название ремикса")
    if set(re.findall(r"\d+", stitle)) != set(re.findall(r"\d+", ctitle)):
        conflicts.append("Различаются числа в названии")
    if delta is not None and delta > max(10, source_duration * .05):
        conflicts.append("Существенно отличается длительность")
    if candidate.get("isAvailable") is False:
        conflicts.append("Результат помечен недоступным")
    if source.get("is_explicit") is not None and candidate.get("isExplicit") is not None and source["is_explicit"] != candidate["isExplicit"]:
        conflicts.append("Различаются explicit/clean")
    if not source_artists:
        reasons.append("В источнике не указан исполнитель")
    if delta is None:
        reasons.append("Не удалось сравнить длительность")
    if search_filter != "songs":
        reasons.append("Видео требует ручной проверки")
    if candidate.get("isAvailable") is not True:
        reasons.append("Доступность результата не подтверждена поиском")
    score = .42 * title_score + .33 * artist_score + .20 * duration_score + .05 * album_score
    strong = (not conflicts and not reasons and title_score >= .93 and artist_score >= .90
              and delta is not None and delta <= max(3, min(5, source_duration * .015)) and score >= .92)
    return {"video_id": candidate.get("videoId"), "url": "https://music.youtube.com/watch?v=" + str(candidate.get("videoId", "")),
            "title": candidate.get("title"), "artists": target_artists,
            "album": album.get("name") if isinstance(album, dict) else album,
            "duration_seconds": target_duration, "search_filter": search_filter,
            "score": round(score, 4), "title_similarity": round(title_score, 4), "artist_similarity": round(artist_score, 4),
            "duration_difference_seconds": round(delta, 3) if delta is not None else None,
            "conflicts": conflicts, "review_reasons": reasons, "strong_evidence": strong,
            "availability_checked": "search_response", "source_versions": sorted(sflags), "target_versions": sorted(cflags)}


def rank_candidates(source, candidates):
    by_id = {}
    for candidate, search_filter in candidates:
        if not candidate.get("videoId"):
            continue
        row = score_candidate(source, candidate, search_filter)
        old = by_id.get(row["video_id"])
        if old is None or (not row["conflicts"], row["strong_evidence"], row["score"]) > (not old["conflicts"], old["strong_evidence"], old["score"]):
            by_id[row["video_id"]] = row
    ranked = sorted(by_id.values(), key=lambda r: (not r["conflicts"], r["score"]), reverse=True)
    if not ranked:
        return {"status": "not_found", "proposed_video_id": None, "candidates": []}
    best = ranked[0]
    competing = next((r for r in ranked[1:] if not r["conflicts"]), None)
    margin = round(best["score"] - competing["score"], 4) if competing else None
    strong = best["strong_evidence"] and (margin is None or margin >= .06)
    return {"status": "strong_candidate" if strong else "needs_review", "proposed_video_id": best["video_id"] if strong else None,
            "score_margin": margin, "candidates": ranked[:8]}


def search_queries(source):
    original = source.get("search_query") or " ".join([*(source.get("artists") or []), source.get("title") or source.get("filename") or ""]).strip()
    with_version = original
    if source.get("version") and normalize(source["version"]) not in normalize(original):
        with_version += " " + source["version"]
    simple = " ".join([*(source.get("artists") or [])[:1], title_core(source.get("title") or source.get("filename"), source.get("version"))]).strip()
    return list(dict.fromkeys(q for q in (with_version, simple) if q))


def sample_items(items, limit):
    if limit is None or limit >= len(items):
        return items
    chosen = {}
    groups = [items[:4], items[-4:], [x for x in items if x.get("source_unavailable")],
              [x for x in items if x.get("is_upload")], [x for x in items if x.get("version")],
              sorted(items, key=lambda x: digest(x["track_id"]))]
    # Seed a small variety, then fill deterministically.
    for group in groups:
        for item in group[:5]:
            if len(chosen) < limit:
                chosen[item["track_id"]] = item
    for item in groups[-1]:
        if len(chosen) >= limit:
            break
        chosen[item["track_id"]] = item
    return list(chosen.values())


class MatchingStopped(Exception):
    """Cancellation must not be converted into a cached search failure."""


class Matcher:
    def __init__(self, client, output, notify=print, sleep=time.sleep, client_factory=None):
        self.client = client
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.notify = notify
        self.sleep = sleep
        self.client_factory = client_factory
        self.thread_client = local()
        self.stopped = Event()
        self.cache_guard = Lock()
        self.query_locks = {}
        self.request_guard = Lock()
        self.next_request_at = 0.0

    def pause(self, delay):
        if self.stopped.is_set():
            raise MatchingStopped()
        if self.sleep is time.sleep:
            if self.stopped.wait(delay):
                raise MatchingStopped()
        else:
            self.sleep(delay)
        if self.stopped.is_set():
            raise MatchingStopped()

    def search_client(self):
        if self.client_factory is None:
            return self.client
        if not hasattr(self.thread_client, "value"):
            self.thread_client.value = self.client_factory()
        return self.thread_client.value

    def search(self, query, filter_):
        key = digest({"query": query, "filter": filter_, "limit": 20})
        target = self.output / "searches" / (key + ".json")
        with self.cache_guard:
            query_lock = self.query_locks.setdefault(key, Lock())
        # Identical queries must share one request and one atomic cache writer.
        with query_lock:
            return self.search_locked(query, filter_, target)

    def search_locked(self, query, filter_, target):
        if self.stopped.is_set():
            raise MatchingStopped()
        if target.exists():
            return json.loads(target.read_text(encoding="utf-8"))["results"]
        for attempt in range(3):
            try:
                # Sessions are thread-local. Request starts retain one shared
                # minimum interval instead of multiplying the rate by workers.
                with self.request_guard:
                    self.pause(max(0, self.next_request_at - time.monotonic()))
                    self.next_request_at = time.monotonic() + .3
                result = self.search_client().search(query, filter=filter_, limit=20, ignore_spelling=True)
                if not isinstance(result, list):
                    raise ApiError("Поиск вернул неизвестный формат ответа.")
                dump_json(target, {"query": query, "filter": filter_, "results": scrub(result), "fetched_at": now()})
                return result
            except MatchingStopped:
                raise
            except Exception as exc:
                if self.stopped.is_set():
                    raise MatchingStopped() from None
                if attempt == 2:
                    raise ApiError("Ошибка чтения поиска YouTube Music: " + type(exc).__name__) from None
                self.pause(2 ** attempt)

    def match(self, source):
        candidates = []
        errors = []
        queries = search_queries(source)
        if not queries:
            return {"status": "missing_metadata", "proposed_video_id": None, "candidates": [], "queries": [], "errors": []}
        for query in queries:
            try:
                candidates.extend((r, "songs") for r in self.search(query, "songs"))
            except ApiError as exc:
                errors.append(str(exc))
            ranked = rank_candidates(source, candidates)
            if ranked["status"] == "strong_candidate":
                break
        ranked = rank_candidates(source, candidates)
        if ranked["status"] != "strong_candidate":
            try:
                candidates.extend((r, "videos") for r in self.search(queries[0], "videos"))
            except ApiError as exc:
                errors.append(str(exc))
            ranked = rank_candidates(source, candidates)
        if errors:
            ranked["status"] = "partial_search" if candidates else "search_error"
            ranked["proposed_video_id"] = None
        return {**ranked, "queries": queries, "errors": errors}

    def process_source(self, source):
        if self.stopped.is_set():
            raise MatchingStopped()
        record = {"source": source, "source_hash": digest(source), **self.match(source)}
        dump_json(self.output / "items" / (digest(source["track_id"]) + ".json"), record)
        return record

    def run(self, snapshot_path, limit=30, workers=1):
        if not isinstance(workers, int) or isinstance(workers, bool) or not 1 <= workers <= 4:
            raise ApiError("Число параллельных треков должно быть от 1 до 4.")
        if workers > 1 and self.client_factory is None:
            raise ApiError("Для параллельного поиска нужны отдельные соединения для каждого потока.")
        snapshot_path = Path(snapshot_path)
        verified = validate_snapshot(snapshot_path)
        if not verified["integrity_ok"]:
            raise ApiError("Сначала восстанови целостность исходного архива.")
        queue_file = snapshot_path / "search_queue.json"
        queue = json.loads(queue_file.read_text(encoding="utf-8"))
        # Older exporter versions did not include explicit/clean in the normalized queue.
        request_index = json.loads((snapshot_path / "requests.json").read_text(encoding="utf-8"))
        explicit = {}
        for request in request_index.values():
            if request.get("path") != "/tracks":
                continue
            payload = json.loads((snapshot_path / request["file"]).read_text(encoding="utf-8"))
            for track in payload.get("result", []):
                if not isinstance(track, dict):
                    continue
                flag = track.get("explicit")
                if flag is None and track.get("contentWarning") == "explicit":
                    flag = True
                if isinstance(flag, bool):
                    explicit[str(track.get("id"))] = flag
        for source in queue["items"]:
            if source["track_id"] in explicit:
                source["is_explicit"] = explicit[source["track_id"]]
        selected = sample_items(queue["items"], limit)
        if len({s["track_id"] for s in selected}) != len(selected):
            raise ApiError("В очереди поиска повторяются исходные ID.")
        rows = [None] * len(selected)
        pending = []
        # Validate every saved record before issuing any new network requests.
        for index, source in enumerate(selected):
            record_path = self.output / "items" / (digest(source["track_id"]) + ".json")
            if record_path.exists():
                previous = json.loads(record_path.read_text(encoding="utf-8"))
                if previous.get("source_hash") != digest(source):
                    raise ApiError("Изменился источник ранее выполненного подбора. Выбери новую папку результатов.")
                rows[index] = previous
            else:
                pending.append((index, source))
        completed = len(selected) - len(pending)
        self.notify(f"Кеш: {completed}/{len(selected)}. Параллельных треков: {workers}.")
        if workers == 1:
            for index, source in pending:
                rows[index] = self.process_source(source)
                completed += 1
                self.notify(f"Подбор {completed}/{len(selected)}: {rows[index]['status']}.")
        else:
            pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="yt-search")
            active = {}
            remaining = iter(pending)
            try:
                while True:
                    while len(active) < workers:
                        item = next(remaining, None)
                        if item is None:
                            break
                        index, source = item
                        active[pool.submit(self.process_source, source)] = index
                    if not active:
                        break
                    done, _ = wait(active, return_when=FIRST_COMPLETED)
                    for future in done:
                        index = active.pop(future)
                        rows[index] = future.result()
                        completed += 1
                        self.notify(f"Подбор {completed}/{len(selected)}: {rows[index]['status']}.")
            except BaseException:
                self.stopped.set()
                raise
            finally:
                # Only up to workers tasks are ever in flight. On interruption,
                # finish their current reads and keep all completed cache files.
                pool.shutdown(wait=True, cancel_futures=True)
        collisions = {}
        for row in rows:
            vid = row.get("proposed_video_id")
            if vid:
                collisions.setdefault(vid, []).append(row["source"]["track_id"])
        collisions = {vid: tids for vid, tids in collisions.items() if len(tids) > 1}
        for row in rows:
            if row.get("proposed_video_id") in collisions:
                row["status"] = "shared_target_review"
        summary = {"tracks": len(rows), "total_source_tracks": len(queue["items"]), "statuses": dict(Counter(r["status"] for r in rows)),
                   "workers": workers,
                   "account_writes": 0, "is_sample": len(rows) < len(queue["items"]),
                   "source_structure_complete": verified["source_summary"]["structure_complete"],
                   "source_queue_sha256": file_sha256(queue_file), "shared_targets": collisions,
                   "scores_are_heuristics_not_probabilities": True}
        dump_json(self.output / "matches.json", {"created_at": now(), "summary": summary, "items": rows})
        self.report(rows, summary)
        return summary

    def report(self, rows, summary):
        esc = lambda value: html.escape(str(value if value is not None else ""))
        body = []
        for row in rows:
            source = row["source"]
            body.append("<section><h2>" + esc(source.get("title") or source.get("filename")) + "</h2><p>" + esc(", ".join(source.get("artists") or [])) + " · " + esc(row["status"]) + "</p>")
            for candidate in row["candidates"]:
                body.append('<p><a rel="noreferrer" href="' + esc(candidate["url"]) + '">' + esc(candidate["title"]) + "</a> – " + esc(", ".join(candidate["artists"])) + " · " + esc(candidate["duration_seconds"]) + " сек. · оценка " + esc(candidate["score"]) + "<br>" + esc("; ".join(candidate["conflicts"] + candidate["review_reasons"])) + "</p>")
            body.append("</section>")
        page = '<!doctype html><html lang="ru"><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; base-uri \'none\'"><title>Подбор YouTube Music</title><style>body{font:16px system-ui;max-width:1000px;margin:30px auto;padding:0 20px}section{border-top:1px solid #ccc;margin-top:25px}a{color:#1856b5}h2{font-size:20px}</style><h1>Кандидаты YouTube Music</h1><p>Это результаты поиска для проверки. Лайки и плейлисты не изменялись. Оценки не являются вероятностью правильного совпадения.</p><p>' + esc(json.dumps(summary["statuses"], ensure_ascii=False)) + "</p>" + "".join(body) + "</html>"
        private_write(self.output / "report.html", page.encode("utf-8"))
