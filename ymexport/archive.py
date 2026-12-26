from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

from .transport import ApiError, dump_json, file_sha256, private_write, scrub


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class Snapshot:
    def __init__(self, path, token=""):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.token = token
        self.index_path = self.path / "requests.json"
        self.index = json.loads(self.index_path.read_text(encoding="utf-8")) if self.index_path.exists() else {}
        self._lock = Lock()

    def request(self, api, key, path, data=None, fresh=False):
        filename = "raw/" + digest({"key": key, "path": path, "data": data}) + ".json"
        target = self.path / filename
        with self._lock:
            cached = None if fresh else self.index.get(key)
        if cached is not None:
            if cached["path"] != path or cached["body"] != data or cached["file"] != filename:
                raise ApiError("Параметры запроса не совпадают с локальным снимком.")
            if not target.exists() or file_sha256(target) != cached["sha256"]:
                raise ApiError("Контрольная сумма сохраненного ответа не совпала.")
            return json.loads(target.read_text(encoding="utf-8"))
        response = scrub(api.request(path, data), self.token)
        dump_json(target, response)
        checksum = file_sha256(target)
        with self._lock:
            self.index[key] = {"path": path, "body": data, "file": filename,
                               "saved_at": now(), "sha256": checksum}
            dump_json(self.index_path, self.index)
        return response

    def save(self, name, value):
        dump_json(self.path / name, scrub(value, self.token))

    def load(self, name):
        target = self.path / name
        if target.exists():
            return json.loads(target.read_text(encoding="utf-8"))
        return None


class MemorySnapshot:
    """In-memory Snapshot variant for monitoring scans: avoids disk thrashing, hashing, and redaction I/O."""

    def __init__(self, token=""):
        self.path = None
        self.token = token
        self._responses: dict[str, dict] = {}
        self._saved: dict[str, object] = {}
        self._lock = Lock()

    def request(self, api, key, path, data=None, fresh=False):
        if not fresh:
            with self._lock:
                cached = self._responses.get(key)
            if cached is not None:
                return cached
        response = api.request(path, data)
        with self._lock:
            self._responses[key] = response
        return response

    def save(self, name, value):
        with self._lock:
            self._saved[name] = value

    def load(self, name):
        with self._lock:
            return self._saved.get(name)


COLUMNS = ["collection_id", "collection_title", "source_position", "track_id", "album_id", "filename", "transfer_method", "search_query",
           "timestamp_raw", "title", "artists", "album", "year", "duration_ms", "version", "isrc",
           "source_unavailable", "is_upload", "metadata_status", "metadata_recovered", "audio_status"]


def flat(row, collection):
    data = dict(row)
    data["collection_title"] = collection["title"]
    data["artists"] = ", ".join(row.get("artists", []))
    data["audio_status"] = row.get("audio", {}).get("status", "not_requested")
    return [data.get(k, "") for k in COLUMNS]


def csv_cell(value):
    # Display untrusted music metadata as text when opened in spreadsheet apps.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def write_outputs(snapshot, library):
    snapshot.save("library.json", library)
    search_items = {}
    for row in library["occurrences"]:
        tid = row["track_id"]
        if not tid:
            continue
        if tid not in search_items:
            search_items[tid] = {k: row.get(k) for k in (
                "track_id", "title", "artists", "album", "duration_ms", "version", "isrc", "filename",
                "is_upload", "source_unavailable", "transfer_method", "search_query", "search_query_source", "search_artist_known")}
            search_items[tid]["occurrences"] = []
        search_items[tid]["occurrences"].append({"collection_id": row["collection_id"], "source_position": row["source_position"]})
    snapshot.save("search_queue.json", {"mode": "catalog_search_for_all_tracks", "items": list(search_items.values()), "account_writes": 0})
    collections = {c["id"]: c for c in library["collections"]}
    for collection in library["collections"]:
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(COLUMNS)
        for row in library["occurrences"]:
            if row["collection_id"] == collection["id"]:
                writer.writerow([csv_cell(v) for v in flat(row, collection)])
        filename = "likes.csv" if collection["type"] == "likes" else "playlists/" + digest(collection["id"])[:20] + ".csv"
        private_write(snapshot.path / filename, stream.getvalue().encode("utf-8-sig"))
        collection["csv_file"] = filename
    subsets = {
        "unavailable.csv": lambda r: r["source_unavailable"],
        "uploads.csv": lambda r: r["is_upload"],
        "needs_review.csv": lambda r: r["metadata_status"] != "identified",
    }
    for filename, predicate in subsets.items():
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(COLUMNS)
        for row in library["occurrences"]:
            if predicate(row):
                writer.writerow([csv_cell(v) for v in flat(row, collections[row["collection_id"]])])
        private_write(snapshot.path / filename, stream.getvalue().encode("utf-8-sig"))
    snapshot.save("library.json", library)

    db_path = snapshot.path / "library.sqlite"
    temp = db_path.with_name("library.sqlite.part")
    temp.unlink(missing_ok=True)
    # Create with private permissions before SQLite opens it.
    private_write(temp, b"")
    with closing(sqlite3.connect(temp)) as db, db:
        db.execute("CREATE TABLE collections (id TEXT PRIMARY KEY, title TEXT, kind TEXT, json TEXT)")
        db.execute("CREATE TABLE occurrences (collection_id TEXT, position INTEGER, track_id TEXT, timestamp_raw TEXT, json TEXT, PRIMARY KEY(collection_id, position))")
        db.executemany("INSERT INTO collections VALUES (?,?,?,?)", [
            (c["id"], c["title"], str(c.get("kind", "")), json.dumps(c, ensure_ascii=False)) for c in library["collections"]])
        db.executemany("INSERT INTO occurrences VALUES (?,?,?,?,?)", [
            (r["collection_id"], r["source_position"], r["track_id"], r.get("timestamp_raw"), json.dumps(r, ensure_ascii=False))
            for r in library["occurrences"]])
    temp.replace(db_path)

    summary = library["summary"]
    esc = lambda x: html.escape(str(x if x is not None else ""))
    rows = []
    for row in library["occurrences"]:
        collection = collections[row["collection_id"]]
        cells = [collection["title"], row["source_position"], row["title"], row.get("filename", ""), ", ".join(row["artists"]),
                 row["track_id"], row.get("timestamp_raw"), row["version"], row["metadata_status"],
                 "да" if row["source_unavailable"] else "нет/неизвестно",
                 row.get("audio", {}).get("status", "not_requested")]
        cls = "problem" if row["metadata_status"] != "identified" or row["source_unavailable"] else ""
        rows.append(f'<tr class="{cls}">' + "".join("<td>" + esc(c) + "</td>" for c in cells) + "</tr>")
    errors = "".join("<li>" + esc(i["message"]) + " (" + esc(i["context"]) + ")</li>" for i in library["issues"])
    page = '''<!doctype html><html lang="ru"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>Экспорт Яндекс Музыки</title><style>
body{font:15px system-ui,sans-serif;margin:24px;color:#202633;background:#fafbfc}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{border:1px solid #d5dbe4;padding:7px;text-align:left}
th{background:#e7edf5;position:sticky;top:0}.problem{background:#fff2d7}h1{font-size:25px}li{margin:6px 0}
</style><h1>Локальный архив Яндекс Музыки</h1>'''
    status = "Структура прошла проверку" if summary["structure_complete"] else "Экспорт требует проверки"
    page += "<p><strong>" + status + "</strong>. Лайков: " + str(summary["liked_occurrences"]) + ", плейлистов: " + str(summary["playlists"]) + ", всех вхождений: " + str(summary["occurrences"]) + ".</p>"
    page += "<p>Серых записей: " + str(summary["unavailable_occurrences"]) + "; без полного названия и исполнителя: " + str(summary["unidentified_occurrences"]) + "; личных загрузок: " + str(summary["upload_occurrences"]) + ".</p>"
    page += "<p>Отдельные таблицы находятся рядом с отчетом: unavailable.csv, uploads.csv, needs_review.csv. Повторы между плейлистами остаются отдельными строками.</p>"
    page += "<p>Порядок строк совпадает с сохраненным ответом Яндекса. Даты сохранены без предположения, что это время первого лайка. Все записи, включая личные загрузки, подготовлены для поиска в каталоге YouTube Music по названию и доступному имени исполнителя. Аудио не скачивается.</p>"
    if errors:
        page += "<h2>Замечания</h2><ul>" + errors + "</ul>"
    page += "<table><thead><tr>" + "".join("<th>" + h + "</th>" for h in ["Плейлист", "Позиция", "Трек", "Имя личного файла", "Исполнители", "Яндекс ID", "Дата источника", "Версия", "Метаданные", "Недоступен", "Аудиофайл"]) + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></html>"
    private_write(snapshot.path / "report.html", page.encode("utf-8"))
    snapshot.save("summary.json", summary)
    manifest = {}
    for path in sorted(snapshot.path.rglob("*")):
        if path.is_file() and path.name not in ("manifest.json", ".lock") and not path.name.endswith(".part"):
            manifest[str(path.relative_to(snapshot.path))] = file_sha256(path)
    snapshot.save("manifest.json", {"algorithm": "sha256", "files": manifest})


def validate_snapshot(path):
    path = Path(path)
    manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    problems = ["Снимок помечен как незавершенный."] if (path / "RUNNING.json").exists() else []
    for name, checksum in manifest["files"].items():
        file = (path / name).resolve()
        if not file.is_relative_to(path.resolve()) or not file.is_file():
            problems.append("Нет файла: " + name)
        elif file_sha256(file) != checksum:
            problems.append("Не совпала контрольная сумма: " + name)
    library = json.loads((path / "library.json").read_text(encoding="utf-8"))
    for collection in library["collections"]:
        entries = [x for x in library["occurrences"] if x["collection_id"] == collection["id"]]
        positions = [x["source_position"] for x in entries]
        if positions != list(range(1, len(entries) + 1)):
            problems.append("Нарушены позиции: " + collection["id"])
        if len(entries) != collection["source_count"]:
            problems.append("Не совпало число исходных записей: " + collection["id"])
    return {"integrity_ok": not problems, "problems": problems, "source_summary": library["summary"]}
