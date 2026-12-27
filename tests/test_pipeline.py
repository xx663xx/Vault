import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from ymexport.pipeline import (
    apply_track_restore,
    load_ledger,
    load_restore_config,
    run_restore_pipeline,
    run_test_playlist,
    save_restore_config,
)
from ymexport.reports import render as render_report
from ymexport.restore import media_tool
from ymexport.sources import find_yandex_replacement, score_external_candidate, score_yandex_candidate
from ymexport.transport import ApiError


class FakeYandexWriteClient:
    """In-memory mock of YandexWriteClient to test crash recovery, positions, and temp playlist flow."""

    def __init__(self, uid="42"):
        self.uid = uid
        self.playlists = {}
        self.next_kind = 2000
        self.likes = []
        self.tracks = {}
        self.probe_responses = {}
        self.search_results = []
        self.upload_calls = 0
        self.like_calls = 0
        self.change_calls = []
        self.fail_on_like = False
        self.fail_on_playlist_change = set()
        self.read_api = self

    def account_uid(self):
        return self.uid

    def result(self, path, data=None):
        if path == "/account/status":
            return {"account": {"uid": self.uid}}
        if path.startswith("/tracks/"):
            tid = path.split("/tracks/", 1)[1]
            if tid in self.probe_responses:
                return self.probe_responses[tid]
            return [self.tracks[tid]] if tid in self.tracks else []
        if path == "/tracks" and data and "track-ids" in data:
            tid = data["track-ids"]
            if ("batch", tid) in self.probe_responses:
                return self.probe_responses[("batch", tid)]
            if tid in self.probe_responses:
                return self.probe_responses[tid]
            return [self.tracks[tid]] if tid in self.tracks else []
        raise AssertionError(f"Unexpected read path: {path}")

    def search_tracks(self, text, *, page=0, nocorrect=True):
        return list(self.search_results)

    def search_albums(self, text, *, page=0):
        return []

    def get_playlist(self, owner_uid, kind):
        key = f"{owner_uid}:{kind}"
        if key not in self.playlists:
            raise ApiError("Не найден", 404)
        pl = self.playlists[key]
        return {
            "owner": {"uid": owner_uid},
            "kind": int(kind),
            "title": pl["title"],
            "revision": pl["revision"],
            "tracks": list(pl["tracks"]),
        }

    def get_likes(self, uid):
        return list(self.likes)

    def create_playlist(self, uid, title, visibility="private"):
        kind = str(self.next_kind)
        self.next_kind += 1
        self.playlists[f"{uid}:{kind}"] = {"title": title, "visibility": visibility, "revision": 1, "tracks": []}
        return {"kind": kind, "title": title, "revision": 1}

    def delete_playlist(self, uid, kind):
        key = f"{uid}:{kind}"
        if key not in self.playlists:
            return False
        del self.playlists[key]
        return True

    def change_playlist(self, uid, kind, revision, diff):
        key = f"{uid}:{kind}"
        if key in self.fail_on_playlist_change:
            raise ApiError("Временный сбой записи плейлиста")
        pl = self.playlists[key]
        assert pl["revision"] == revision
        tracks = list(pl["tracks"])
        for op in diff:
            if op["op"] == "delete":
                del tracks[op["from"]:op["to"]]
            elif op["op"] == "insert":
                at = op["at"]
                for i, tr in enumerate(op["tracks"]):
                    tracks.insert(at + i, {"id": tr["id"], "albumId": tr.get("albumId", "")})
        pl["tracks"] = tracks
        pl["revision"] += 1
        self.change_calls.append((key, diff))
        return self.get_playlist(uid, kind)

    def like_tracks(self, uid, track_refs):
        self.like_calls += 1
        if self.fail_on_like:
            raise ApiError("Временный сбой лайка")
        for ref in track_refs:
            tid, _, aid = ref.partition(":")
            if not any(x["id"] == tid for x in self.likes):
                self.likes.insert(0, {"id": tid, "albumId": aid})
        return True

    def ugc_upload_url(self, uid, kind, filename, visibility="private"):
        self.upload_calls += 1
        ugc_id = f"ugc-{self.upload_calls}"
        self._pending_upload = (f"{uid}:{kind}", ugc_id)
        return {
            "post-target": f"https://loader.music.yandex.ru/upload/{ugc_id}",
            "ugc-track-id": ugc_id,
        }

    def ugc_upload_file(self, post_target, file_path, filename=None):
        pl_key, ugc_id = self._pending_upload
        self.playlists[pl_key]["tracks"].append({"id": ugc_id, "albumId": ""})
        self.playlists[pl_key]["revision"] += 1
        self.tracks[ugc_id] = {
            "id": ugc_id,
            "available": True,
            "state": "playable",
            "trackSource": "UGC",
            "title": "Test Track",
            "ugcArtistName": "Test Artist",
            "coverUri": "avatars.yandex.net/get-music-user-content/1/cover/%%",
            "durationMs": 3000,
        }
        return "CREATED"

    def wait_ugc_playable(self, track_id, **kwargs):
        return self.tracks[track_id]

    def ugc_track_change(self, track_id, artist, title):
        self.tracks[track_id]["title"] = title
        self.tracks[track_id]["ugcArtistName"] = artist
        return True

    def verify_track_playable(self, track_id):
        tr = self.tracks.get(track_id)
        if not tr or tr.get("available") is not True:
            raise ApiError("Недоступен")
        return {"track": tr, "stream_options": 1, "best_bitrate_kbps": 320}


class MatchingAndSourcesTests(unittest.TestCase):
    def test_yandex_catalog_matching_rejects_wrong_version_and_duration(self):
        source = {
            "track_id": "100",
            "title": "The Bay 6, Pt. 1",
            "version": "",
            "artists": ["DAVI"],
            "album": "The Bay 6",
            "duration_ms": 383860,
        }
        # Exact catalog duplicate under another ID
        good = {
            "id": "999",
            "available": True,
            "title": "The Bay 6, Pt. 1",
            "artists": [{"name": "DAVI"}],
            "albums": [{"id": 55, "title": "The Bay 6"}],
            "durationMs": 383900,
        }
        # Radio edit (wrong duration)
        short = {**good, "id": "998", "durationMs": 241000}
        # Slowed version (wrong version flag)
        slowed = {**good, "id": "997", "title": "The Bay 6, Pt. 1 (Slowed)"}
        # Part 2 (different number)
        part2 = {**good, "id": "996", "title": "The Bay 6, Pt. 2"}

        self.assertIsNotNone(score_yandex_candidate(source, good))
        self.assertIsNone(score_yandex_candidate(source, short))
        self.assertIsNone(score_yandex_candidate(source, slowed))
        self.assertIsNone(score_yandex_candidate(source, part2))

    def test_external_candidate_matching_prefers_exact_and_rejects_previews(self):
        source = {
            "track_id": "63387802",
            "title": "The Bay 6, Pt. 1",
            "version": "",
            "artists": ["DAVI"],
            "duration_ms": 383860,
        }
        sc_exact = {
            "id": "305219813",
            "title": "The Bay 6 (pt. 1)",
            "uploader": "DAVI [Official]",
            "duration": 383.912,
            "url": "https://soundcloud.com/davi/the-bay-6-pt-1",
        }
        sc_preview = {**sc_exact, "id": "1", "duration": 30.0}
        yt_topic = {
            "id": "DHu67ZYKXxE",
            "title": "The Bay 6 (pt. 1)",
            "uploader": "DAVI - Topic",
            "duration": 384,
            "url": "https://www.youtube.com/watch?v=DHu67ZYKXxE",
        }
        yt_radio = {**yt_topic, "id": "bad", "duration": 241}

        s_sc = score_external_candidate(source, sc_exact, "soundcloud")
        s_yt = score_external_candidate(source, yt_topic, "youtube")
        self.assertIsNotNone(s_sc)
        self.assertIsNotNone(s_yt)
        self.assertIsNone(score_external_candidate(source, sc_preview, "soundcloud"))
        self.assertIsNone(score_external_candidate(source, yt_radio, "youtube"))


class PipelineRecoveryTests(unittest.TestCase):
    def _make_audio(self, folder: Path):
        ffmpeg = media_tool("ffmpeg")
        src = folder / "track.flac"
        subprocess.run(
            [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
             "-metadata", "title=Test Track", "-metadata", "artist=Test Artist",
             "-metadata", "album=Test Album", str(src)],
            check=True,
        )
        subprocess.run(
            [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=c=navy:s=64x64",
             "-frames:v", "1", str(src.with_suffix(".jpg"))],
            check=True,
        )
        return src

    def test_conflicting_probe_postpones_restore(self):
        client = FakeYandexWriteClient()
        client.probe_responses["100"] = [{"id": "100", "available": False, "error": "no-rights"}]
        client.probe_responses[("batch", "100")] = [{"id": "100", "available": True}]
        state = {
            "updated_at": "2026-12-25T10:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {"100": {"status": "unavailable", "metadata": {
                "title": "Flaky", "artists": ["A"], "album": "B", "duration_ms": 3000}}},
            "events": [{"track_id": "100", "kind": "platform_unavailable", "at": "2026-12-25T10:00:00+00:00",
                        "previous_memberships": {"likes": {"title": "Мне нравится", "positions": [1]}}}],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = run_restore_pipeline(state, root / "lib", root / "out", client, apply_writes=True, allow_external=False)
            self.assertEqual(report["counts"], {"availability_unconfirmed": 1})
            self.assertEqual(client.upload_calls, 0)
            self.assertEqual(client.like_calls, 0)

    def test_yandex_catalog_duplicate_restores_positions_and_likes_without_upload(self):
        client = FakeYandexWriteClient()
        client.probe_responses["100"] = [{"id": "100", "available": False, "error": "no-rights"}]
        client.playlists["42:10"] = {
            "title": "хаус", "revision": 1,
            "tracks": [{"id": "1", "albumId": "1"}, {"id": "2", "albumId": "2"}, {"id": "3", "albumId": "3"}],
        }
        client.tracks["555"] = {"id": "555", "available": True, "title": "Exact Song", "artists": [{"name": "Artist"}]}
        client.search_results = [{
            "id": "555", "available": True, "title": "Exact Song",
            "artists": [{"name": "Artist"}], "albums": [{"id": 77, "title": "Album"}], "durationMs": 180000,
        }]
        state = {
            "updated_at": "2026-12-25T10:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "42:10", "owner_uid": "42", "title": "хаус"}],
            "tracks": {"100": {"status": "unavailable", "platform_loss": True, "first_platform_loss": "2026-12-25T10:00:00+00:00",
                               "memberships": {}, "historical_memberships": {"likes": {"title": "Мне нравится", "positions": [5]},
                                                                           "42:10": {"title": "хаус", "positions": [2]}},
                               "metadata": {"title": "Exact Song", "artists": ["Artist"], "album": "Album", "duration_ms": 180000}}},
            "events": [{"track_id": "100", "kind": "platform_unavailable", "at": "2026-12-25T10:00:00+00:00",
                        "to": "unavailable",
                        "previous_memberships": {
                            "likes": {"title": "Мне нравится", "positions": [5]},
                            "42:10": {"title": "хаус", "positions": [2]},
                        }}],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = run_restore_pipeline(state, root / "lib", root / "out", client, apply_writes=True, allow_external=False)
            self.assertEqual(report["counts"], {"restored": 1})
            self.assertEqual(client.upload_calls, 0)
            self.assertEqual([t["id"] for t in client.playlists["42:10"]["tracks"]], ["1", "555", "2", "3"])
            self.assertEqual(client.likes[0]["id"], "555")
            ledger = load_ledger(root / "out", "42")
            html_out = render_report(state, True, restore_ledger=ledger)
            self.assertIn("Восстановлен", html_out)
            self.assertIn("555", html_out)
            self.assertIn("добавлен, поз. 2", html_out)

    def test_likes_only_temp_playlist_flow_and_crash_recovery(self):
        try:
            media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

        client = FakeYandexWriteClient()
        client.probe_responses["200"] = [{"id": "200", "available": False, "error": "no-rights"}]
        state = {
            "updated_at": "2026-12-25T10:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {"200": {"status": "unavailable", "metadata": {
                "title": "Test Track", "artists": ["Test Artist"], "album": "Test Album", "duration_ms": 3000}}},
            "events": [{"track_id": "200", "kind": "platform_unavailable", "at": "2026-12-25T10:00:00+00:00",
                        "previous_memberships": {"likes": {"title": "Мне нравится", "positions": [12]}}}],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "lib"
            lib.mkdir()
            self._make_audio(lib)

            # Simulate crash right at liking step after uploading into temp private playlist.
            client.fail_on_like = True
            r1 = run_restore_pipeline(state, lib, root / "out", client, apply_writes=True, allow_external=False)
            self.assertEqual(r1["counts"], {"failed": 1})
            self.assertEqual(client.upload_calls, 1)
            # Temp playlist must NOT be deleted before like succeeds!
            self.assertEqual(len(client.playlists), 1)

            # Now recover after failure: must NOT re-upload, must finish like, delete temp playlist, verify playable!
            client.fail_on_like = False
            r2 = run_restore_pipeline(state, lib, root / "out", client, apply_writes=True, allow_external=False)
            self.assertEqual(r2["counts"], {"restored": 1})
            self.assertEqual(client.upload_calls, 1)  # Uploaded ONCE!
            self.assertEqual(len(client.playlists), 0)  # Temp playlist deleted!
            self.assertEqual(client.likes[0]["id"], "ugc-1")
            ledger = load_ledger(root / "out", "42")
            self.assertTrue(ledger["tracks"]["200"]["temp_playlist_deleted"])
            self.assertTrue(ledger["tracks"]["200"]["playback_verified"])

    def test_single_upload_reused_across_multiple_playlists_and_reordered(self):
        try:
            media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

        client = FakeYandexWriteClient()
        client.probe_responses["300"] = [{"id": "300", "available": False, "error": "no-rights"}]
        client.playlists["42:10"] = {
            "title": "ночной", "revision": 1,
            "tracks": [{"id": "a", "albumId": "1"}, {"id": "b", "albumId": "1"}, {"id": "c", "albumId": "1"}],
        }
        client.playlists["42:20"] = {
            "title": "хаус", "revision": 1,
            "tracks": [{"id": "x", "albumId": "1"}, {"id": "y", "albumId": "1"}],
        }
        state = {
            "updated_at": "2026-12-25T10:00:00+00:00",
            "account_uid": "42",
            "collections": [
                {"id": "42:10", "owner_uid": "42", "title": "ночной"},
                {"id": "42:20", "owner_uid": "42", "title": "хаус"},
                {"id": "999:1", "owner_uid": "999", "title": "Мой 2023"},
            ],
            "tracks": {"300": {"status": "unavailable", "metadata": {
                "title": "Test Track", "artists": ["Test Artist"], "album": "Test Album", "duration_ms": 3000}}},
            "events": [{"track_id": "300", "kind": "platform_unavailable", "at": "2026-12-25T10:00:00+00:00",
                        "previous_memberships": {
                            "likes": {"title": "Мне нравится", "positions": [1]},
                            "42:10": {"title": "ночной", "positions": [2]},
                            "42:20": {"title": "хаус", "positions": [1]},
                            "999:1": {"title": "Мой 2023", "positions": [5]},
                        }}],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "lib"
            lib.mkdir()
            self._make_audio(lib)

            report = run_restore_pipeline(state, lib, root / "out", client, apply_writes=True, allow_external=False)
            self.assertEqual(report["counts"], {"restored": 1})
            self.assertEqual(client.upload_calls, 1)
            # Moved to index 1 (pos 2) in first playlist and inserted at index 0 (pos 1) in second playlist!
            self.assertEqual([t["id"] for t in client.playlists["42:10"]["tracks"]], ["a", "ugc-1", "b", "c"])
            self.assertEqual([t["id"] for t in client.playlists["42:20"]["tracks"]], ["ugc-1", "x", "y"])
            self.assertEqual(client.likes[0]["id"], "ugc-1")
            ledger = load_ledger(root / "out", "42")
            self.assertEqual(ledger["tracks"]["300"]["destinations"]["999:1"]["status"], "skipped_unwritable")

    def test_config_switch_defaults_to_disabled(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "restore-config.json"
            self.assertFalse(load_restore_config(p)["auto_restore_real_playlists"])
            save_restore_config({"auto_restore_real_playlists": True}, p)
            self.assertTrue(load_restore_config(p)["auto_restore_real_playlists"])

    def test_transient_error_never_wipes_existing_copy_or_reuploads(self):
        try:
            media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

        client = FakeYandexWriteClient()
        client.probe_responses["400"] = [{"id": "400", "available": False, "error": "no-rights"}]
        client.playlists["42:10"] = {"title": "p1", "revision": 1, "tracks": []}
        client.playlists["42:20"] = {"title": "p2", "revision": 1, "tracks": []}
        state = {
            "updated_at": "2026-12-25T10:00:00+00:00",
            "account_uid": "42",
            "collections": [
                {"id": "42:10", "owner_uid": "42", "title": "p1"},
                {"id": "42:20", "owner_uid": "42", "title": "p2"},
            ],
            "tracks": {"400": {"status": "unavailable", "metadata": {
                "title": "Test Track", "artists": ["Test Artist"], "album": "Test Album", "duration_ms": 3000}}},
            "events": [{"track_id": "400", "kind": "platform_unavailable", "at": "2026-12-25T10:00:00+00:00",
                        "previous_memberships": {
                            "42:10": {"title": "p1", "positions": [1]},
                            "42:20": {"title": "p2", "positions": [1]},
                        }}],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "lib"
            lib.mkdir()
            self._make_audio(lib)

            # Fail on 2nd playlist -> partial restore with copy_track_id='ugc-1'
            client.fail_on_playlist_change.add("42:20")
            r1 = run_restore_pipeline(state, lib, root / "out", client, apply_writes=True, allow_external=False)
            self.assertEqual(r1["counts"], {"partial": 1})
            self.assertEqual(client.upload_calls, 1)

            # Transient 503 during verify_track_playable must NOT wipe copy_track_id or re-upload!
            orig_verify = client.verify_track_playable
            client.verify_track_playable = lambda tid: (_ for _ in ()).throw(ApiError("HTTP 503", 503))
            r2 = run_restore_pipeline(state, lib, root / "out", client, apply_writes=True, allow_external=False)
            self.assertEqual(r2["counts"], {"partial": 1})
            self.assertEqual(client.upload_calls, 1)
            self.assertEqual(load_ledger(root / "out", "42")["tracks"]["400"]["copy_track_id"], "ugc-1")

            # Flaky probe flips status to availability_unconfirmed; next run recovers and finishes p2!
            client.verify_track_playable = orig_verify
            client.probe_responses[("batch", "400")] = [{"id": "400", "available": True}]
            run_restore_pipeline(state, lib, root / "out", client, apply_writes=True, allow_external=False)
            self.assertEqual(load_ledger(root / "out", "42")["tracks"]["400"]["status"], "availability_unconfirmed")

            client.probe_responses.pop(("batch", "400"))
            client.fail_on_playlist_change.clear()
            r4 = run_restore_pipeline(state, lib, root / "out", client, apply_writes=True, allow_external=False)
            self.assertEqual(r4["counts"], {"restored": 1})
            self.assertEqual(client.upload_calls, 1)
            self.assertEqual(client.playlists["42:20"]["tracks"][0]["id"], "ugc-1")

    def test_deleted_owned_playlist_falls_back_to_temp_playlist_for_likes(self):
        try:
            media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

        client = FakeYandexWriteClient()
        client.probe_responses["500"] = [{"id": "500", "available": False, "error": "no-rights"}]
        # Note: playlist 42:99 does NOT exist in client.playlists (deleted by user!)
        state = {
            "updated_at": "2026-12-25T10:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "42:99", "owner_uid": "42", "title": "удаленный"}],
            "tracks": {"500": {"status": "unavailable", "metadata": {
                "title": "Test Track", "artists": ["Test Artist"], "album": "Test Album", "duration_ms": 3000}}},
            "events": [{"track_id": "500", "kind": "platform_unavailable", "at": "2026-12-25T10:00:00+00:00",
                        "previous_memberships": {
                            "42:99": {"title": "удаленный", "positions": [1]},
                            "likes": {"title": "Мне нравится", "positions": [3]},
                        }}],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "lib"
            lib.mkdir()
            self._make_audio(lib)

            report = run_restore_pipeline(state, lib, root / "out", client, apply_writes=True, allow_external=False)
            self.assertEqual(report["counts"], {"restored": 1})
            self.assertEqual(client.likes[0]["id"], "ugc-1")
            self.assertEqual(len(client.playlists), 0)
            ledger = load_ledger(root / "out", "42")
            self.assertEqual(ledger["tracks"]["500"]["destinations"]["42:99"]["status"], "playlist_deleted")
            self.assertTrue(ledger["tracks"]["500"]["temp_playlist_deleted"])

    def test_auto_cleanup_removes_temp_mp3_and_downloads_after_restore(self):
        try:
            media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

        client = FakeYandexWriteClient()
        client.probe_responses["600"] = [{"id": "600", "available": False, "error": "no-rights"}]
        state = {
            "updated_at": "2026-12-25T10:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {"600": {"status": "unavailable", "metadata": {
                "title": "Test Track", "artists": ["Test Artist"], "album": "Test Album", "duration_ms": 3000}}},
            "events": [{"track_id": "600", "kind": "platform_unavailable", "at": "2026-12-25T10:00:00+00:00",
                        "previous_memberships": {"likes": {"title": "Мне нравится", "positions": [1]}}}],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "lib"
            lib.mkdir()
            self._make_audio(lib)
            dl_dir = root / "out" / "downloads" / "600"
            dl_dir.mkdir(parents=True)
            (dl_dir / "source.m4a").write_bytes(b"temp")

            report = run_restore_pipeline(
                state, lib, root / "out", client,
                apply_writes=True, allow_external=False, cleanup_after_restore=True,
            )
            self.assertEqual(report["counts"], {"restored": 1})
            self.assertFalse((root / "out" / "600.mp3").exists())
            self.assertFalse(dl_dir.exists())
            ledger = load_ledger(root / "out", "42")
            self.assertTrue(ledger["tracks"]["600"].get("cleaned_up_at"))

    def test_retry_cooldown_skips_repeat_search_until_library_changes(self):
        client = FakeYandexWriteClient()
        client.probe_responses["700"] = [{"id": "700", "available": False, "error": "no-rights"}]
        state = {
            "updated_at": "2026-12-25T10:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {"700": {"status": "unavailable", "metadata": {
                "title": "Rare Track", "artists": ["Nobody"], "album": "Alb", "duration_ms": 180000}}},
            "events": [{"track_id": "700", "kind": "platform_unavailable", "at": "2026-12-25T10:00:00+00:00",
                        "previous_memberships": {"likes": {"title": "Мне нравится", "positions": [1]}}}],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "lib"
            lib.mkdir()
            with patch("ymexport.pipeline.search_external_candidates", return_value=[]) as mock_search:
                run_restore_pipeline(state, lib, root / "out", client, apply_writes=False, retry_not_found_days=3)
                self.assertEqual(mock_search.call_count, 1)
                # Second run within cooldown must NOT hit SoundCloud/YouTube again.
                run_restore_pipeline(state, lib, root / "out", client, apply_writes=False, retry_not_found_days=3)
                self.assertEqual(mock_search.call_count, 1)
                # Dropping a new file into the library breaks cooldown immediately.
                (lib / "added.txt").write_text("new")
                run_restore_pipeline(state, lib, root / "out", client, apply_writes=False, retry_not_found_days=3)
                self.assertEqual(mock_search.call_count, 2)

    def test_soundcloud_prod_and_exclusive_tags_and_bare_feat_are_cleaned(self):
        flee = {
            "track_id": "96039033",
            "title": "FLEE",
            "version": "",
            "artists": ["JUUGBOIIXANTANA"],
            "duration_ms": 126720,
        }
        sc_entry = {
            "id": "1161700996",
            "title": "JUUGBOIIXANTANA - FLEE (P. MAILYOSHEEM) [DJ BANNED + KOTAROLA EXCLUSIVE]",
            "uploader": "@djkotarola",
            "duration": 126.766,
            "url": "https://soundcloud.com/djkotarola/flee",
        }
        self.assertIsNotNone(score_external_candidate(flee, sc_entry, "soundcloud"))
        # Must still reject a slowed remix even if exclusive tag is present!
        sc_slowed = {**sc_entry, "title": "JUUGBOIIXANTANA - FLEE (Slowed) [EXCLUSIVE]"}
        self.assertIsNone(score_external_candidate(flee, sc_slowed, "soundcloud"))

    def test_scheduler_uses_1800_from_config_and_notifies_on_token_expiry(self):
        from datetime import datetime
        from types import SimpleNamespace
        from zoneinfo import ZoneInfo
        from ymexport.scheduler import execute

        zone = ZoneInfo("Asia/Irkutsk")
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            save_restore_config({"schedule_hour": 18, "schedule_minute": 0},
                                project / "data" / "monitoring" / "restore-config.json")
            # At 18:10 with last run at 17:50 -> DUE under 18:00 schedule!
            (project / "data" / "monitoring" / "last-run.json").write_text(
                json.dumps({"updated_at": datetime(2026, 10, 30, 17, 50, tzinfo=zone).isoformat()}),
                encoding="utf-8",
            )
            runner = MagicMock(return_value=SimpleNamespace(returncode=41))
            notifier = MagicMock(return_value=True)
            rc = execute(project, clock=lambda: datetime(2026, 10, 30, 18, 10, tzinfo=zone),
                         runner=runner, notifier=notifier)
            self.assertEqual(rc, 41)
            notifier.assert_called_once()
            # Second failure within 24h must NOT spam notification.
            rc2 = execute(project, force=True, clock=lambda: datetime(2026, 10, 30, 19, 30, tzinfo=zone),
                          runner=runner, notifier=notifier)
            self.assertEqual(rc2, 41)
            self.assertEqual(notifier.call_count, 1)

    def test_smart_queries_label_tag_stripping_and_mixed_unmixed_fallback(self):
        from ymexport.sources import build_search_queries

        # 1. [BOOTLEG CLUB] matches album BOOTLEG CLUB VA 2 -> not misclassified as bootleg remix!
        urazov = {
            "track_id": "119292118",
            "title": "Blestyasheye",
            "version": "",
            "artists": ["Urazov Audio"],
            "album": "BOOTLEG CLUB VA 2",
            "duration_ms": 283200,
        }
        sc_welofi = {
            "id": "1643878422",
            "title": "Urazov Audio – Blestyasheye [BOOTLEG CLUB]",
            "uploader": "welofi",
            "duration": 283.246,
            "url": "https://soundcloud.com/welofi/blestyasheye",
        }
        self.assertIsNotNone(score_external_candidate(urazov, sc_welofi, "soundcloud"))

        # 2. Multi-variant queries try co-artists and remix without Mixed/feat noise!
        renegades = {
            "track_id": "111293685",
            "title": "Renegades (Mat Zo Remix; Mixed)",
            "version": "Mat Zo Remix; Mixed",
            "artists": ["Thomas Sagstad", "Tyler Michaud"],
            "album": "Russia Goes Clubbing (Stage 003)",
            "duration_ms": 206080,
        }
        qs = build_search_queries(renegades)
        self.assertTrue(any("Mat Zo Remix" in q and "Mixed" not in q for q in qs), qs)
        self.assertTrue(any("Tyler Michaud" in q for q in qs), qs)

        # 3. Unmixed fallback matches exact remix full version for (Mixed) cuts, rejects DJ sets!
        sc_full = {
            "id": "306734590",
            "title": "Renegades (Mat Zo Remix)",
            "uploader": "Thomas Sagstad",
            "duration": 427.78,
            "url": "https://soundcloud.com/ts/renegades",
        }
        sc_dj_set = {**sc_full, "id": "dj", "duration": 3600.0}
        self.assertIsNone(score_external_candidate(renegades, sc_full, "soundcloud", allow_unmixed_fallback=False))
        matched_full = score_external_candidate(renegades, sc_full, "soundcloud", allow_unmixed_fallback=True)
        self.assertIsNotNone(matched_full)
        self.assertEqual(matched_full["match_mode"], "unmixed_full_version")
        self.assertIsNone(score_external_candidate(renegades, sc_dj_set, "soundcloud", allow_unmixed_fallback=True))

    def test_network_error_does_not_trigger_3day_cooldown(self):
        client = FakeYandexWriteClient()
        client.probe_responses["800"] = [{"id": "800", "available": False, "error": "no-rights"}]
        state = {
            "updated_at": "2026-12-25T10:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {"800": {"status": "unavailable", "metadata": {
                "title": "Song", "artists": ["Artist"], "album": "Alb", "duration_ms": 180000}}},
            "events": [{"track_id": "800", "kind": "platform_unavailable", "at": "2026-12-25T10:00:00+00:00",
                        "previous_memberships": {"likes": {"title": "Мне нравится", "positions": [1]}}}],
        }

        def flaky_search(source, *, error_sink=None, **kwargs):
            if error_sink is not None:
                error_sink.append("soundcloud: SSL UNEXPECTED_EOF_WHILE_READING")
            return []

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch("ymexport.pipeline.search_external_candidates", side_effect=flaky_search) as mock_search:
                r1 = run_restore_pipeline(state, root / "lib", root / "out", client, apply_writes=False, retry_not_found_days=3)
                self.assertEqual(r1["counts"], {"network_error": 1})
                # Next run MUST retry immediately (no 3-day cooldown on network_error)!
                run_restore_pipeline(state, root / "lib", root / "out", client, apply_writes=False, retry_not_found_days=3)
                self.assertEqual(mock_search.call_count, 2)

    def test_cookies_only_used_for_youtube_and_safari_ignored_on_windows(self):
        from ymexport.sources import _yt_dlp_base_opts

        with patch("ymexport.pipeline.load_restore_config", return_value={"youtube_cookies_browser": "safari"}):
            # SoundCloud / flat search never loads browser cookies.
            opts_no = _yt_dlp_base_opts(use_cookies=False)
            self.assertNotIn("cookiesfrombrowser", opts_no)
            # On macOS, YouTube loads safari cookies.
            with patch("ymexport.platform_utils.IS_WINDOWS", False):
                opts_mac = _yt_dlp_base_opts(use_cookies=True)
                self.assertEqual(opts_mac.get("cookiesfrombrowser"), ("safari",))
            # On Windows, safari does not exist and must be ignored cleanly without crashing.
            with patch("ymexport.platform_utils.IS_WINDOWS", True):
                opts_win = _yt_dlp_base_opts(use_cookies=True)
                self.assertNotIn("cookiesfrombrowser", opts_win)

    def test_cookie_load_error_recognizes_windows_chrome_lock_and_dpapi(self):
        from ymexport.sources import _is_cookie_load_error

        self.assertTrue(_is_cookie_load_error(
            "ERROR: Could not copy Chrome cookie database. See https://github.com/yt-dlp/yt-dlp/issues/7271"
        ))
        self.assertTrue(_is_cookie_load_error("ERROR: Failed to decrypt with DPAPI"))
        self.assertTrue(_is_cookie_load_error("Could not find firefox cookies database"))
        self.assertTrue(_is_cookie_load_error("Operation not permitted"))
        self.assertFalse(_is_cookie_load_error("Sign in to confirm you're not a bot"))


if __name__ == "__main__":
    unittest.main()
