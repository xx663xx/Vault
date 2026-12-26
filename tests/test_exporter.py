import hashlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from ymexport.__main__ import main
from ymexport.archive import Snapshot, validate_snapshot
from ymexport.demo import DemoApi
from ymexport.exporter import Exporter, chronology, identify_metadata, is_upload, search_input, track_identity
from ymexport.transport import API, ApiError, Http, MediaRedirect, NoRedirect, Yandex, device_login, download_upload, safe_media_url, scrub


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name) / "snapshot"

    def tearDown(self):
        self.temp.cleanup()

    def run_export(self, api=None, **kwargs):
        api = api or DemoApi()
        return Exporter(api, Snapshot(self.folder, api.token), notify=lambda _: None, **kwargs).run()

    def test_order_repeats_metadata_and_recovery(self):
        result = self.run_export()
        entries = result["occurrences"]
        self.assertEqual([e["track_id"] for e in entries if e["collection_id"] == "123:1"], ["1", "2", "1", "upload-one"])
        self.assertEqual([e["track_id"] for e in entries if e["collection_id"] == "likes"], ["1", "2", "3", "4"])
        first = entries[0]
        self.assertEqual(first["title"], "Обычный трек")
        self.assertEqual(first["artists"], ["Первый", "Второй"])
        self.assertEqual(first["version"], "Original")
        self.assertEqual(entries[1]["title"], "Серый восстановленный трек")
        self.assertTrue(entries[1]["metadata_recovered"])
        self.assertFalse(entries[0]["metadata_recovered"])
        self.assertEqual(entries[2]["metadata_status"], "id_only")
        self.assertEqual(entries[4]["original_index"], 0)
        self.assertEqual(entries[4]["timestamp_raw"], "2020-01-01T00:00:00Z")
        upload = next(e for e in entries if e["track_id"] == "upload-one")
        self.assertTrue(upload["is_upload"])
        self.assertEqual(upload["title"], "Моя запись")
        self.assertEqual(upload["artists"], ["Автор файла"])
        self.assertTrue(validate_snapshot(self.folder)["integrity_ok"])
        csv_paths = [c["csv_file"] for c in result["collections"]]
        self.assertEqual(len(set(csv_paths)), len(csv_paths))
        self.assertEqual(result["summary"]["account_writes"], 0)
        for path in self.folder.rglob("*"):
            if path.is_file():
                self.assertNotIn(DemoApi.token.encode(), path.read_bytes())

    def test_empty_likes_do_not_skip_playlists(self):
        result = self.run_export(DemoApi(empty_likes=True))
        self.assertEqual(result["summary"]["liked_occurrences"], 0)
        self.assertEqual(result["summary"]["playlists"], 3)
        self.assertTrue(result["summary"]["structure_complete"])

    def test_personal_uploads_go_to_catalog_search_without_downloading(self):
        with patch("ymexport.exporter.download_upload") as download:
            result = self.run_export()
        download.assert_not_called()
        upload = next(e for e in result["occurrences"] if e["track_id"] == "upload-one")
        self.assertEqual(upload["transfer_method"], "catalog_search")
        self.assertEqual(upload["search_query"], "Автор файла Моя запись")
        queue = json.loads((self.folder / "search_queue.json").read_text())
        self.assertTrue(any(x["track_id"] == "upload-one" for x in queue["items"]))
        self.assertEqual(len(queue["items"]), result["summary"]["unique_track_ids"])

    def test_2005_likes_order_is_independent_of_batch_response(self):
        result = self.run_export(DemoApi(count=2005))
        likes = [e for e in result["occurrences"] if e["collection_id"] == "likes"]
        self.assertEqual(len(likes), 2005)
        self.assertEqual([e["track_id"] for e in likes], [str(n) for n in range(1, 2006)])
        self.assertEqual(likes[-1]["title"], "Трек 2005")
        self.assertTrue(result["summary"]["structure_complete"])

    def test_failed_metadata_batch_preserves_all_refs_and_reports_error(self):
        result = self.run_export(DemoApi(fail_batch=True))
        self.assertEqual(result["summary"]["liked_occurrences"], 4)
        self.assertEqual(result["summary"]["occurrences"], 9)
        self.assertGreater(result["summary"]["metadata_request_errors"], 0)
        self.assertTrue(result["summary"]["structure_complete"])

    def test_change_of_likes_marks_structure_incomplete(self):
        result = self.run_export(DemoApi(changed=True))
        self.assertFalse(result["summary"]["structure_complete"])
        self.assertTrue(any(i["type"] == "source_changed" for i in result["issues"]))

    def test_changing_album_metadata_is_not_a_change_in_playlist_membership(self):
        class AlbumChange(DemoApi):
            def __init__(self):
                super().__init__()
                self.reads = 0
            def request(self, path, data=None):
                result = super().request(path, data)
                if path == "/users/123/playlists/1":
                    self.reads += 1
                    if self.reads > 1:
                        result["result"]["tracks"][0]["track"]["albums"][0]["coverUri"] = "changed-cover"
                return result
        self.assertTrue(self.run_export(AlbumChange())["summary"]["structure_complete"])

    def test_playlist_count_mismatch_cannot_pass(self):
        class Truncated(DemoApi):
            def request(self, path, data=None):
                result = super().request(path, data)
                if path == "/users/123/playlists/1":
                    result["result"]["trackCount"] = 5
                return result
        result = self.run_export(Truncated())
        self.assertFalse(result["summary"]["structure_complete"])

    def test_playlist_permission_failure_keeps_other_playlists(self):
        class Forbidden(DemoApi):
            def request(self, path, data=None):
                if path == "/users/456/playlists/7":
                    raise ApiError("Недоступен", 403)
                return super().request(path, data)
        result = self.run_export(Forbidden())
        self.assertFalse(result["summary"]["structure_complete"])
        self.assertEqual(result["summary"]["playlists"], 3)
        self.assertTrue(any(e["track_id"] == "upload-one" for e in result["occurrences"]))

    def test_unknown_saved_playlist_is_not_silently_ignored(self):
        class Unknown(DemoApi):
            def request(self, path, data=None):
                result = super().request(path, data)
                if path == "/users/123/likes/playlists":
                    result["result"].append({"id": "unknown"})
                return result
        self.assertFalse(self.run_export(Unknown())["summary"]["structure_complete"])

    def test_resume_reuses_initial_references_and_rechecks_end(self):
        self.run_export()
        api = DemoApi()
        self.run_export(api)
        paths = [p for p, _ in api.calls]
        self.assertEqual(paths.count("/users/123/likes/tracks"), 1)
        self.assertNotIn("/tracks", paths)

    def test_resume_rejects_another_account(self):
        self.run_export()
        api = DemoApi()
        original = api.result
        api.result = lambda path, data=None: {"account": {"uid": 999}} if path == "/account/status" else original(path, data)
        with self.assertRaises(ApiError):
            self.run_export(api)

    def test_corruption_is_detected(self):
        self.run_export()
        (self.folder / "likes.csv").write_text("corrupted")
        self.assertFalse(validate_snapshot(self.folder)["integrity_ok"])

    def test_running_marker_rejects_old_archive(self):
        self.run_export()
        (self.folder / "RUNNING.json").write_text("{}")
        self.assertFalse(validate_snapshot(self.folder)["integrity_ok"])

    def test_untrusted_html_is_escaped(self):
        class HtmlMetadata(DemoApi):
            def __init__(self):
                super().__init__()
                self.tracks["1"]["title"] = "<script>alert('x')</script>"
        self.run_export(HtmlMetadata())
        page = (self.folder / "report.html").read_text()
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_pagination_marker_blocks_completeness(self):
        class Paged(DemoApi):
            def request(self, path, data=None):
                result = super().request(path, data)
                if path == "/users/123/likes/tracks":
                    result["result"]["library"]["pager"] = {"total": 100}
                return result
        self.assertFalse(self.run_export(Paged())["summary"]["structure_complete"])

    def test_missing_id_keeps_a_slot(self):
        class Missing(DemoApi):
            def request(self, path, data=None):
                result = super().request(path, data)
                if path == "/users/123/likes/tracks":
                    result["result"]["library"]["tracks"].append({"timestamp": "2020-01-01"})
                return result
        result = self.run_export(Missing())
        self.assertEqual(result["summary"]["liked_occurrences"], 5)
        self.assertFalse(result["summary"]["structure_complete"])

    def test_catalog_own_flag_does_not_trigger_audio_download(self):
        api = DemoApi()
        for key, track in api.tracks.items():
            if key != "upload-one":
                track["trackSource"] = "OWN"
        with patch("ymexport.exporter.download_upload", return_value={"status": "not_obtained"}) as download:
            result = self.run_export(api, include_audio=True)
        self.assertEqual(download.call_count, 1)
        self.assertEqual(download.call_args.args[1], "upload-one")
        self.assertEqual(result["summary"]["upload_occurrences"], 1)

    def test_foreign_upload_is_not_downloaded(self):
        api = DemoApi()
        api.tracks["upload-one"]["userInfo"]["uid"] = 999
        with patch("ymexport.exporter.download_upload") as download:
            result = self.run_export(api, include_audio=True)
        download.assert_not_called()
        upload = next(e for e in result["occurrences"] if e["track_id"] == "upload-one")
        self.assertEqual(upload["audio"]["status"], "ownership_not_confirmed")

    def test_parallel_audio_keeps_source_order_and_processes_each_id_once(self):
        api = DemoApi()
        for key in ("1", "2", "3"):
            api.tracks[key].update({"trackSource": "UGC", "filename": key + ".mp3", "userInfo": {"uid": 123}})
        active = 0
        maximum = 0
        calls = []
        lock = threading.Lock()
        def download(api, tid, path):
            nonlocal active, maximum
            with lock:
                calls.append(tid)
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.02)
            with lock:
                active -= 1
            return {"status": "not_obtained"}
        with patch("ymexport.exporter.download_upload", side_effect=download):
            result = self.run_export(api, include_audio=True)
        self.assertEqual(len(calls), len(set(calls)))
        self.assertGreater(maximum, 1)
        self.assertLessEqual(maximum, 3)
        self.assertEqual([e["track_id"] for e in result["occurrences"] if e["collection_id"] == "123:1"], ["1", "2", "1", "upload-one"])


class TransportTests(unittest.TestCase):
    def test_mutating_routes_and_cross_domain_paths_blocked_before_network(self):
        http = Mock()
        api = Yandex("secret", http=http)
        for path, data in [("/users/1/likes/tracks/add-multiple", None), ("/tracks", {"other": "x"}), ("https://evil.example", None), ("/users/1/playlists/1/change-relative", {})]:
            with self.assertRaises(ApiError):
                api.request(path, data)
        http.json.assert_not_called()

    def test_only_api_receives_authorization(self):
        http = Mock()
        http.json.return_value = {"result": []}
        Yandex("secret", http=http).request("/tracks", {"track-ids": "1"})
        args = http.json.call_args.args
        self.assertEqual(args[0], API + "/tracks")
        self.assertEqual(args[2]["Authorization"], "OAuth secret")

    def test_retries_429_but_not_401(self):
        opener = Mock()
        error = urllib.error.HTTPError(API, 429, "Rate limit", {"Retry-After": "1"}, io.BytesIO(b""))
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"result": []}'
        opener.open.side_effect = [error, response]
        sleep = Mock()
        self.assertEqual(Http(opener, sleep).json(API), {"result": []})
        sleep.assert_called_once_with(1)
        opener.open.side_effect = urllib.error.HTTPError(API, 401, "no", {}, io.BytesIO(b"secret"))
        with self.assertRaises(ApiError) as context:
            Http(opener, sleep).json(API)
        self.assertEqual(context.exception.status, 401)
        self.assertNotIn("secret", str(context.exception))

    def test_redirect_never_forwards_authorization(self):
        with self.assertRaises(ApiError):
            NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example")

    def test_media_redirect_can_follow_only_allowlisted_hosts_without_credentials(self):
        request = __import__('urllib.request', fromlist=['Request']).Request("https://a.yandex.net/file", headers={"Authorization": "OAuth secret", "Cookie": "secret", "Referer": "https://a.yandex.net/signed"})
        result = MediaRedirect().redirect_request(request, None, 302, "", {}, "https://b.storage.yandex.net/file")
        self.assertFalse(result.has_header("Authorization"))
        self.assertFalse(result.has_header("Cookie"))
        self.assertFalse(result.has_header("Referer"))
        with self.assertRaises(ApiError):
            MediaRedirect().redirect_request(request, None, 302, "", {}, "https://evil.example/file")

    def test_scrub_recursive_secrets(self):
        value = {"access_token": "secret", "nested": {"downloadInfoUrl": "https://x.yandex.net/signed", "cookie": "value"}, "title": "secret title", "url": "https://user:password@x.yandex.net/a?sign=secret#token"}
        result = scrub(value, "secret")
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("password", json.dumps(result))
        self.assertEqual(result["url"], "https://x.yandex.net/a")

    def test_media_hosts_are_allowlisted(self):
        for url in ("http://localhost/a", "https://yandex.net.evil.example/a", "https://user:password@x.yandex.net/a", "file:///tmp/a", "https://x.yandex.net:444/a"):
            with self.assertRaises(ApiError):
                safe_media_url(url)
        self.assertEqual(safe_media_url("http://x.storage.yandex.net/file"), "https://x.storage.yandex.net/file")

    def test_device_flow_keeps_token_out_of_notifications(self):
        http = Mock()
        http.json.side_effect = [{"device_code": "device-secret", "user_code": "ABCD", "verification_url": "https://ya.ru/device", "expires_in": 300}, {"error": "authorization_pending"}, {"access_token": "very-secret-token"}]
        messages = []
        token = device_login(http, notify=messages.append, open_browser=False, clock=lambda: 0)
        self.assertEqual(token, "very-secret-token")
        self.assertNotIn(token, " ".join(messages))
        self.assertNotIn("device-secret", " ".join(messages))

    def test_audio_download_has_no_authorization_and_checksum(self):
        with tempfile.TemporaryDirectory() as temp:
            api = Mock()
            api.result.return_value = [{"codec": "mp3", "preview": False, "direct": True, "downloadInfoUrl": "https://x.storage.yandex.net/file", "bitrateInKbps": 320}]
            response = Mock()
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            response.headers = {"Content-Type": "audio/mpeg", "Content-Length": "3"}
            response.read.side_effect = [b"abc", b""]
            api.http.media_opener.open.return_value = response
            result = download_upload(api, "upload", Path(temp) / "audio")
            self.assertEqual(result["sha256"], hashlib.sha256(b"abc").hexdigest())
            self.assertEqual((Path(temp) / "audio.mp3").read_bytes(), b"abc")
            call = api.http.media_opener.open.call_args
            self.assertIsInstance(call.args[0], str)
            self.assertNotIn("headers", call.kwargs)

    def test_preview_is_not_archived_as_full_audio(self):
        api = Mock()
        api.result.return_value = [{"codec": "mp3", "preview": True, "downloadInfoUrl": "https://x.yandex.net/preview"}]
        with self.assertRaises(ApiError):
            download_upload(api, "upload", Path("unused"))
        api.http.media_opener.open.assert_not_called()


class ModelTests(unittest.TestCase):
    def test_upload_without_artist_can_be_searched_by_filename(self):
        value = search_input({"filename": "Artist - Track.mp3", "artists": []})
        self.assertEqual(value["search_query"], "Artist - Track")
        self.assertEqual(value["search_query_source"], "filename")

    def test_unknown_artist_does_not_pollute_query(self):
        self.assertEqual(search_input({"title": "Track", "artists": ["Unknown Artist"]})["search_query"], "Track")

    def test_catalog_and_ugc_flags(self):
        self.assertFalse(is_upload({"trackSource": "OWN"}))
        self.assertFalse(is_upload({"trackSource": "OWN_REPLACED_TO_UGC"}))
        self.assertTrue(is_upload({"trackSource": "UGC", "filename": "file.mp3", "userInfo": {"uid": 123}}))

    def test_optional_album_and_string_upload_id(self):
        self.assertEqual(track_identity({"id": "ugc-id"}), ("ugc-id", ""))

    def test_dates_never_reorder_source(self):
        refs = [{"timestamp": "2020-02-01T00:00:00Z"}, {"timestamp": "2020-01-01T00:00:00Z"}, {"timestamp": "2020-01-01T00:00:00Z"}, {}]
        before = deepcopy(refs)
        result = chronology(refs)
        self.assertEqual(result["observed_direction"], "newest_first")
        self.assertEqual(result["missing_or_invalid_timestamps"], 1)
        self.assertEqual(refs, before)

    def test_version_and_isrc_preserved(self):
        row = identify_metadata([("single", {"title": "Name", "artists": [{"name": "A"}], "version": "Live", "isrc": "TEST"})])
        self.assertEqual(row["version"], "Live")
        self.assertEqual(row["isrc"], "TEST")


if __name__ == "__main__":
    unittest.main()
