import json
import subprocess
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import numpy as np

from ymexport.archive import MemorySnapshot
from ymexport.audio_quality import SAMPLE_RATE, analyze_audio_quality
from ymexport.exporter import Exporter
from ymexport.pipeline import (
    _cleanup_track_artifacts,
    acquire_copy_source,
    load_ledger,
    load_manual_sources,
    restore_deleted_playlist,
)
from ymexport.reports import render as render_report
from ymexport.restore import matches_isrc, media_tool
from ymexport.scheduler import execute
from ymexport.telegram_bot import TelegramBotController

from tests.test_audio_quality import _write_wav
from tests.test_pipeline import FakeYandexWriteClient
from tests.test_telegram_bot import FakeTgApi


class AuditRegressionsTests(unittest.TestCase):
    def test_manual_file_never_deleted_on_cleanup_or_ignore(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "manual"
            out = root / "queue"
            previews = out / "previews"
            lib.mkdir()
            previews.mkdir(parents=True)

            user_audio = lib / "rare_vinyl_rip.flac"
            user_audio.write_bytes(b"FLAC-USER-DATA")
            temp_preview = previews / "501.mp3"
            temp_preview.write_bytes(b"TEMP-PREVIEW")

            # 1. _cleanup_track_artifacts must delete temp_preview inside out, but NEVER user_audio outside out.
            entry = {
                "source_track_id": "501",
                "prepared_file": "",
                "preview_file": str(temp_preview),
                "preview_source_file": str(user_audio),
            }
            _cleanup_track_artifacts(out, entry, library_dir=lib)
            self.assertTrue(user_audio.is_file(), "User-owned audio file must never be unlinked")
            self.assertFalse(temp_preview.exists(), "Temporary preview inside queue dir must be cleaned")

            # 2. TelegramBotController._cb_ignore must also preserve user_audio while deleting temp preview.
            temp_preview2 = previews / "502.mp3"
            temp_preview2.write_bytes(b"TEMP-PREVIEW-2")
            (out / "restore-state.json").write_text(json.dumps({
                "schema": 1,
                "account_uid": "42",
                "tracks": {
                    "502": {
                        "source_track_id": "502",
                        "title": "Song",
                        "artist": "Artist",
                        "status": "low_audio_quality",
                        "preview_file": str(temp_preview2),
                        "preview_source_file": str(user_audio),
                    }
                },
            }), encoding="utf-8")
            api = FakeTgApi()
            ctrl = TelegramBotController(
                api, "555",
                config_path=root / "cfg.json",
                state_path=root / "state.json",
                queue_dir=out,
                library_dir=lib,
                tg_state_path=root / "tg.json",
                token_path=root / "tok.json",
                sched_status_path=root / "sched.json",
            )
            ctrl.handle_callback({"id": "c1", "message": {"chat": {"id": 555}, "message_id": 1}, "data": "ignore:502"})
            self.assertTrue(user_audio.is_file(), "Ignore action must never unlink user-owned manual audio file")
            self.assertFalse(temp_preview2.exists(), "Ignore action must unlink temporary preview inside queue dir")

    def test_matches_isrc_handles_missing_duration_ms(self):
        info = {"format": {"duration": "185.2", "tags": {"ISRC": "USRC17607839"}}}
        self.assertTrue(matches_isrc(info, {"isrc": "USRC17607839", "duration_ms": None}))
        short_info = {"format": {"duration": "2.0", "tags": {"ISRC": "USRC17607839"}}}
        self.assertFalse(matches_isrc(short_info, {"isrc": "USRC17607839", "duration_ms": None}))

    def test_silent_audio_is_rejected_by_quality_analyzer(self):
        try:
            ffmpeg = media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            silent_wav = root / "silent.wav"
            silent_mp3 = root / "silent.mp3"
            _write_wav(silent_wav, np.zeros((SAMPLE_RATE * 4, 2), dtype=np.float32))
            subprocess.run([ffmpeg, "-v", "error", "-i", str(silent_wav), "-b:a", "192k", str(silent_mp3)], check=True)
            q = analyze_audio_quality(silent_mp3)
            self.assertFalse(q["acceptable"], q)
            self.assertTrue(any("беззвуч" in r for r in q["reject_reasons"]), q)

    def test_custom_cover_invalidates_cached_prepared_mp3(self):
        try:
            ffmpeg = media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

        from PIL import Image

        client = FakeYandexWriteClient()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "lib"
            out = root / "out"
            lib.mkdir()
            out.mkdir()
            src_wav = lib / "track.wav"
            subprocess.run(
                [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=6", str(src_wav)],
                check=True,
            )
            cover1 = lib / "cover1.jpg"
            cover2 = lib / "cover2.jpg"
            Image.new("RGB", (500, 500), (20, 40, 200)).save(cover1, format="JPEG")
            Image.new("RGB", (500, 500), (220, 30, 30)).save(cover2, format="JPEG")

            (lib / "manual-sources.json").write_text(json.dumps({
                "301": {"file": str(src_wav), "cover_file": str(cover1), "skip_quality_check": True},
            }), encoding="utf-8")
            entry = {
                "source_track_id": "301",
                "title": "Song",
                "raw_title": "Song",
                "artist": "Artist",
                "artists": ["Artist"],
                "album": "Alb",
                "duration_ms": 6000,
                "status": "pending",
            }
            state = {"account_uid": "42", "tracks": {}}
            res1 = acquire_copy_source(client, state, entry, [], lib, out, allow_external=False, notify=lambda *_: None)
            self.assertEqual(res1["status"], "ready")
            first_cover_file = res1["cover_file"]

            # Now user replaces cover_file with cover2 -> must NOT reuse cached MP3 with old cover!
            (lib / "manual-sources.json").write_text(json.dumps({
                "301": {"file": str(src_wav), "cover_file": str(cover2), "skip_quality_check": True},
            }), encoding="utf-8")
            res2 = acquire_copy_source(client, state, res1, [], lib, out, allow_external=False, notify=lambda *_: None)
            self.assertEqual(res2["status"], "ready")
            self.assertNotEqual(res2["cover_file"], first_cover_file)

    def test_restore_deleted_playlist_resolves_missing_album_ids(self):
        class BatchTracksClient(FakeYandexWriteClient):
            def get_tracks(self, track_ids):
                return [self.tracks[tid] for tid in track_ids if tid in self.tracks]

        client = BatchTracksClient()
        client.tracks["11"] = {"id": "11", "available": True, "albums": [{"id": 909, "title": "Alb"}]}
        # Deleted playlist 42:10 is ALREADY gone from state["collections"] (as happens after next monitor scan).
        state = {
            "account_uid": "42",
            "updated_at": "2026-12-27T10:00:00+00:00",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {
                "10": {
                    "status": "present",
                    "historical_memberships": {"42:10": {"title": "Старый", "positions": [1]}},
                    "metadata": {"title": "First", "artists": ["A"], "album_id": "707"},
                },
                "11": {
                    "status": "present",
                    "historical_memberships": {"42:10": {"title": "Старый", "positions": [2]}},
                    "metadata": {"title": "Second", "artists": ["B"]},
                },
            },
            "events": [],
        }
        ledger = {
            "schema": 1,
            "account_uid": "42",
            "tracks": {
                "99": {
                    "source_track_id": "99",
                    "destinations": {"42:10": {"id": "42:10", "kind": "owned_playlist", "title": "Старый", "status": "playlist_deleted"}},
                }
            },
            "test_runs": {},
        }
        with TemporaryDirectory() as tmp:
            res = restore_deleted_playlist(client, state, ledger, Path(tmp), "42:10", notify=lambda *_: None)
            new_tracks = client.playlists[res["new_playlist_id"]]["tracks"]
            self.assertEqual(new_tracks, [
                {"id": "10", "albumId": "707"},
                {"id": "11", "albumId": "909"},
            ])

    def test_report_excludes_ignored_from_queue_count_and_avoids_duplicate_version(self):
        state = {
            "updated_at": "2026-12-27T10:00:00+00:00",
            "collections": [],
            "tracks": {
                "1": {
                    "status": "unavailable",
                    "platform_loss": True,
                    "first_platform_loss": "2026-12-26T10:00:00+00:00",
                    "memberships": {},
                    "historical_memberships": {"likes": {"title": "Мне нравится", "positions": [1]}},
                    "metadata": {"title": "Track (VIP)", "version": "VIP", "artists": ["Artist"]},
                }
            },
            "events": [],
        }
        ledger = {"tracks": {"1": {"status": "ignored"}}}
        page = render_report(state, problems=True, restore_ledger=ledger)
        self.assertIn("В очереди <strong>0</strong>", page)
        self.assertIn("Track (VIP)", page)
        self.assertNotIn("Track (VIP) (VIP)", page)

    def test_awaiting_cover_handles_plain_text_and_https_url_and_clamps_progress_pct(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "lib"
            lib.mkdir()
            (lib / "manual-sources.json").write_text(
                json.dumps({"515": "https://soundcloud.com/a/b"}), encoding="utf-8"
            )
            api = FakeTgApi()
            ctrl = TelegramBotController(
                api, "555",
                config_path=root / "cfg.json",
                state_path=root / "state.json",
                queue_dir=root / "queue",
                library_dir=lib,
                tg_state_path=root / "tg.json",
                token_path=root / "tok.json",
                sched_status_path=root / "sched.json",
            )
            # Clamp live progress percent to 100 even if completed > total.
            txt = ctrl._format_live_progress("восстановление", {
                "kind": "restore", "index": 2, "total": 2, "track": "A – B",
                "stage": "ok", "restored": ["A – B", "C – D", "E – F"], "ready": [], "failed": [],
            })
            self.assertIn("100%", txt)
            self.assertNotIn("150%", txt)

            # Enter awaiting_cover state for 515.
            ctrl.handle_callback({"id": "c1", "message": {"chat": {"id": 555}, "message_id": 1}, "data": "coverpick:515"})
            # Plain text should remind about photo/URL instead of dumping home menu.
            ctrl.handle_message({"chat": {"id": 555}, "text": "привет"})
            self.assertIn("Отправь фото обложки", api.sent[-1][1])
            # Sending HTTPS cover URL saves cover_url while preserving audio URL.
            ctrl.handle_message({"chat": {"id": 555}, "text": "https://cdn.example.com/art.jpg"})
            ms = load_manual_sources(lib)
            self.assertEqual(ms["515"]["url"], "https://soundcloud.com/a/b")
            self.assertEqual(ms["515"]["cover_url"], "https://cdn.example.com/art.jpg")
            self.assertIn("Ссылка на обложку сохранена", api.sent[-1][1])

    def test_fast_monitor_reused_playlist_end_verification_ignores_missing_timestamps(self):
        class ExtraPlaylistApi:
            token = "tok"

            def request(self, path, data=None):
                return {"result": self.result(path, data)}

            def result(self, path, data=None):
                if path == "/account/status":
                    return {"account": {"uid": "42"}}
                if path == "/users/42/likes/tracks":
                    return {"library": {"revision": 1, "tracks": []}}
                if path == "/users/42/playlists/list":
                    return [{"owner": {"uid": "42"}, "kind": 10, "title": "pl", "revision": 5, "trackCount": 1}]
                if path == "/users/42/likes/playlists":
                    return []
                if path == "/users/42/playlists/10":
                    return {
                        "owner": {"uid": "42"}, "kind": 10, "title": "pl", "revision": 5, "trackCount": 1,
                        "tracks": [{"id": "101", "albumId": "1", "timestamp": "2026-01-01T00:00:00Z", "originalIndex": 0}],
                    }
                if path == "/users/99/playlists/7":
                    return {
                        "owner": {"uid": "99"}, "kind": 7, "title": "ext", "revision": 1, "trackCount": 0, "tracks": [],
                    }
                if path == "/tracks" and data:
                    return [{"id": "101", "title": "Song", "artists": [{"name": "A"}], "available": True}]
                raise AssertionError(f"Unexpected {path}")

        known_collections = [{
            "id": "42:10", "title": "pl", "revision": 5, "declared_count": 1, "cached_refs": [["101", "1"]],
        }]
        # Passing extra_playlists forces end-of-run playlist re-verification even in fast_monitor mode.
        res = Exporter(
            ExtraPlaylistApi(),
            MemorySnapshot("tok"),
            notify=lambda *_: None,
            fast_monitor=True,
            extra_playlists=[("99", "7")],
            known_collections=known_collections,
            read_workers=1,
        ).run()
        self.assertEqual(res["issues"], [])

    def test_load_ledger_adopts_empty_uid_and_scheduler_marks_exit_42_skipped_busy(self):
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            out = project / "queue"
            out.mkdir()
            (out / "restore-state.json").write_text(json.dumps({
                "schema": 1, "account_uid": "", "tracks": {}, "test_runs": {},
            }), encoding="utf-8")
            ledger = load_ledger(out, "42")
            self.assertEqual(ledger["account_uid"], "42")

            runner = Mock(return_value=SimpleNamespace(returncode=42))
            now_dt = datetime(2026, 12, 27, 20, 0, tzinfo=ZoneInfo("UTC"))
            rc = execute(project, force=True, clock=lambda: now_dt, runner=runner)
            self.assertEqual(rc, 42)
            sched_st = json.loads((project / "data/monitoring/scheduler-status.json").read_text(encoding="utf-8"))
            self.assertEqual(sched_st["decision"], "skipped_busy")


if __name__ == "__main__":
    unittest.main()
