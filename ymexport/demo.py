"""Synthetic examples used for a safe preview and offline integration tests."""
from copy import deepcopy

from .transport import ApiError


class DemoApi:
    token = "synthetic-secret-never-export"

    def __init__(self, empty_likes=False, fail_batch=False, changed=False, count=4):
        self.calls = []
        self.empty_likes = empty_likes
        self.fail_batch = fail_batch
        self.changed = changed
        self.count = count
        self.likes_reads = 0
        self.tracks = {
            "1": {"id": "1", "title": "Обычный трек", "artists": [{"name": "Первый"}, {"name": "Второй"}], "durationMs": 210000, "version": "Original", "available": True, "albums": [{"id": 10, "title": "Альбом", "year": 2020}]},
            "2": {"id": "2", "error": "no-rights"},
            "3": {"id": "3", "error": "not-found"},
            "upload-one": {"id": "upload-one", "trackSource": "UGC", "userInfo": {"uid": 123}, "filename": "my_file.mp3", "metaData": {"title": "Моя запись", "artist": "Автор файла"}, "available": True},
        }
        for n in range(4, count + 1):
            self.tracks[str(n)] = {"id": str(n), "title": "Трек " + str(n), "artists": [{"name": "Исполнитель"}], "available": True}

    def request(self, path, data=None):
        self.calls.append((path, data))
        if path == "/account/status":
            result = {"account": {"uid": 123}}
        elif path == "/users/123/likes/tracks":
            self.likes_reads += 1
            ids = [str(n) for n in range(1, self.count + 1)] if not self.empty_likes else []
            result = {"library": {"revision": 2 if self.changed and self.likes_reads > 1 else 1,
                                  "tracks": [{"id": t, "timestamp": f"2020-01-{(i % 28) + 1:02d}T12:00:00+03:00"} for i, t in enumerate(ids)]}}
        elif path == "/users/123/playlists/list":
            result = [{"owner": {"uid": 123}, "kind": 1, "title": "Мои/треки"}, {"owner": {"uid": 123}, "kind": 2, "title": "Мои?треки"}]
        elif path == "/users/123/likes/playlists":
            result = [{"playlist": {"owner": {"uid": 456}, "kind": 7, "title": "Сохраненный плейлист"}}]
        elif path == "/users/123/playlists/1":
            result = {"title": "Мои/треки", "kind": 1, "revision": 5, "trackCount": 4,
                      "description": "<script>alert('test')</script>", "visibility": "private", "tracks": [
                          {"id": "1", "timestamp": "2020-01-01T00:00:00Z", "originalIndex": 0, "track": self.tracks["1"]},
                          {"id": "2", "timestamp": "2020-01-02T00:00:00Z", "originalIndex": 1, "track": self.tracks["2"]},
                          {"id": "1", "timestamp": "2020-01-03T00:00:00Z", "originalIndex": 2, "track": self.tracks["1"]},
                          {"id": "upload-one", "timestamp": "2020-01-04T00:00:00Z", "originalIndex": 3, "track": self.tracks["upload-one"]}]}
        elif path == "/users/123/playlists/2":
            result = {"title": "Мои?треки", "kind": 2, "revision": 1, "trackCount": 0, "tracks": []}
        elif path == "/users/456/playlists/7":
            result = {"title": "Сохраненный плейлист", "kind": 7, "revision": 1, "trackCount": 1, "tracks": [{"id": "3", "track": self.tracks["3"]}]}
        elif path == "/tracks" and data is not None:
            if self.fail_batch:
                raise ApiError("Искусственный сбой партии.")
            ids = [x.split(":")[0] for x in data["track-ids"].split(",")]
            # Deliberately return a different order from the request.
            result = [self.tracks[t] for t in reversed(ids) if t in self.tracks]
        elif path.startswith("/tracks/"):
            tid = path.removeprefix("/tracks/")
            if tid == "2":
                result = [{"id": "2", "title": "Серый восстановленный трек", "artists": [{"name": "Архивный исполнитель"}], "available": False}]
            elif tid in self.tracks:
                result = [self.tracks[tid]]
            else:
                raise ApiError("Нет такой демонстрационной записи.", 404)
        else:
            raise AssertionError("Unexpected request: " + path)
        return {"result": deepcopy(result)}

    def result(self, path, data=None):
        return self.request(path, data)["result"]
