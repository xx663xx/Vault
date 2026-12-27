import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ymexport.monitor import backup_state_file, load_state_with_fallback, merge_library
from ymexport.pipeline import (
    acquire_copy_source,
    list_deleted_playlists,
    load_manual_sources,
    restore_deleted_playlist,
)
from ymexport.restore import media_tool, probe
from ymexport.sources import find_relaxed_external_candidates
from ymexport.telegram_bot import TelegramBotController
from ymexport.telegram_notify import (
    notify_restore_changes,
    save_credentials,
    seed_state_from_ledger,
)

from tests.test_pipeline import FakeYandexWriteClient
from tests.test_telegram_bot import FakeTgApi


class ExtendedFakeTgApi(FakeTgApi):
    def __init__(self):
        super().__init__()
        self.documents = []

    def send_document(self, chat_id, file_path, *, caption="", reply_markup=None):
        self.documents.append((str(chat_id), Path(file_path), caption, reply_markup))
        return True


class NewFeaturesTests(unittest.TestCase):
    def test_deleted_owned_playlist_tracked_without_ledger_and_restorable(self):
        api = FakeYandexWriteClient()
        # First scan: user owns playlist 42:10 with 2 healthy tracks + temp playlist.
        lib1 = {
            "account_uid": "42",
            "finished_at": "2026-12-26T10:00:00+00:00",
            "issues": [],
            "summary": {},
            "collections": [
                {"id": "likes", "title": "Мне нравится", "type": "likes"},
                {
                    "id": "42:10", "title": "Любимый микс", "type": "playlist",
                    "owner_uid": "42", "visibility": "public", "source_count": 2,
                    "cached_refs": [["101", "501"], ["102", "502"]],
                },
                {
                    "id": "42:99", "title": "Восстановление (временный)", "type": "playlist",
                    "owner_uid": "42", "visibility": "private", "source_count": 1,
                    "cached_refs": [["101", "501"]],
                },
            ],
            "occurrences": [
                {"collection_id": "42:10", "source_position": 1, "track_id": "101", "album_id": "501",
                 "title": "One", "artists": ["A"], "source_unavailable": False, "metadata_status": "identified"},
                {"collection_id": "42:10", "source_position": 2, "track_id": "102", "album_id": "502",
                 "title": "Two", "artists": ["B"], "source_unavailable": False, "metadata_status": "identified"},
            ],
        }
        state1 = merge_library(None, lib1, api)

        # Second scan: both 42:10 and temporary 42:99 are gone; tracks 101 and 102 remain in likes.
        lib2 = {
            "account_uid": "42",
            "finished_at": "2026-12-27T10:00:00+00:00",
            "issues": [],
            "summary": {},
            "collections": [{"id": "likes", "title": "Мне нравится", "type": "likes"}],
            "occurrences": [
                {"collection_id": "likes", "source_position": 1, "track_id": "101", "album_id": "501",
                 "title": "One", "artists": ["A"], "source_unavailable": False, "metadata_status": "identified"},
                {"collection_id": "likes", "source_position": 2, "track_id": "102", "album_id": "502",
                 "title": "Two", "artists": ["B"], "source_unavailable": False, "metadata_status": "identified"},
            ],
        }
        state2 = merge_library(state1, lib2, api)
        self.assertIn("42:10", state2["deleted_collections"])
        self.assertNotIn("42:99", state2["deleted_collections"])

        # Empty ledger (no missing tracks!) still lists deleted playlist 42:10!
        empty_ledger = {"schema": 1, "account_uid": "42", "tracks": {}, "test_runs": {}}
        deleted = list_deleted_playlists(state2, empty_ledger)
        self.assertEqual(len(deleted), 1)
        self.assertEqual(deleted[0]["playlist_id"], "42:10")
        self.assertEqual(deleted[0]["track_count"], 2)

        with TemporaryDirectory() as tmp:
            res = restore_deleted_playlist(api, state2, empty_ledger, Path(tmp), "42:10", notify=lambda *_: None)
            self.assertEqual(res["tracks_added"], 2)
            self.assertEqual(api.playlists[res["new_playlist_id"]]["tracks"], [
                {"id": "101", "albumId": "501"},
                {"id": "102", "albumId": "502"},
            ])
            # Once recreated, it no longer appears as deleted.
            self.assertEqual(list_deleted_playlists(state2, empty_ledger), [])

    def test_state_backup_rotation_and_corrupted_state_fallback(self):
        with TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            for i in range(5):
                state_path.write_text(json.dumps({"schema": 1, "tracks": {str(i): {"status": "present"}}}), encoding="utf-8")
                backup_state_file(state_path, keep=3)
            backups = sorted((Path(tmp) / "state-backups").glob("state-*.json.gz"))
            self.assertEqual(len(backups), 3)

            # Corrupt state.json -> load_state_with_fallback recovers newest backup automatically.
            state_path.write_text("{corrupted-json", encoding="utf-8")
            recovered = load_state_with_fallback(state_path)
            self.assertIsNotNone(recovered)
            self.assertIn("4", recovered["tracks"])

    def test_missing_cover_reuses_downloaded_audio_without_redownloading(self):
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
            dl_dir = out / "downloads" / "616" / "cand_0"
            dl_dir.mkdir(parents=True)
            dl_wav = dl_dir / "source.wav"
            subprocess.run(
                [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=6", str(dl_wav)],
                check=True,
            )
            dl_info = probe(dl_wav)
            entry = {
                "source_track_id": "616",
                "title": "Coverless",
                "raw_title": "Coverless",
                "artist": "Artist",
                "artists": ["Artist"],
                "album": "",
                "duration_ms": 6000,
                "status": "pending",
            }
            state = {"account_uid": "42", "tracks": {}}

            # First run: audio succeeds, cover is missing -> saves pending_audio_file.
            dl_meta = {
                "platform": "soundcloud",
                "url": "https://soundcloud.com/a/coverless",
                "webpage_url": "https://soundcloud.com/a/coverless",
                "thumbnail": "",
                "match_mode": "exact",
                "score": 0.99,
                "actual_duration_s": 6.0,
                "audio_info": dl_info,
                "audio_quality": {
                    "acceptable": True, "quality_score": 88.0, "cutoff_hz": 18000,
                    "artifact_index": 0.05, "stereo_mode": "stereo", "candidates_compared": 1,
                },
            }
            with patch("ymexport.pipeline.search_external_candidates", return_value=[{"url": "u"}]), \
                 patch("ymexport.pipeline.select_best_external_audio", return_value=(dl_wav, dl_meta, [], "")), \
                 patch("ymexport.pipeline.resolve_artwork", return_value=(None, "")):
                res1 = acquire_copy_source(client, state, entry, [], lib, out, allow_external=True, notify=lambda *_: None)
            self.assertEqual(res1["status"], "missing_cover")
            self.assertEqual(res1["pending_audio_file"], str(dl_wav))

            # User sends a cover photo -> second run MUST NOT search/download externally!
            cover_path = lib / "telegram_cover_616.jpg"
            Image.new("RGB", (600, 600), (10, 140, 90)).save(cover_path, format="JPEG")
            (lib / "manual-sources.json").write_text(
                json.dumps({"616": {"cover_file": str(cover_path)}}), encoding="utf-8"
            )
            with patch("ymexport.pipeline.search_external_candidates", side_effect=AssertionError("Must reuse pending_audio_file")):
                res2 = acquire_copy_source(client, state, res1, [], lib, out, allow_external=True, notify=lambda *_: None)
            self.assertEqual(res2["status"], "ready")
            self.assertEqual(res2["cover_source"], "manual_cover_file")
            self.assertEqual(res2["pending_audio_file"], "")

    def test_relaxed_candidates_and_telegram_1tap_picker(self):
        fake_entries = [
            {"id": "1", "title": "Artist - Rare Song (Extended Outro)", "uploader": "FanChannel",
             "duration": 265, "webpage_url": "https://www.youtube.com/watch?v=abc1"},
            {"id": "2", "title": "Rare Song", "uploader": "Artist - Topic",
             "duration": 212, "webpage_url": "https://www.youtube.com/watch?v=abc2"},
        ]
        with patch("ymexport.sources._ydl_extract_with_retry", return_value={"entries": fake_entries}):
            found = find_relaxed_external_candidates(
                {"title": "Rare Song", "artists": ["Artist"], "duration_ms": 210000}, max_results=3
            )
        self.assertGreaterEqual(len(found), 1)
        self.assertEqual(found[0]["url"], "https://www.youtube.com/watch?v=abc2")

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            qdir = root / "queue"
            lib = root / "lib"
            qdir.mkdir()
            (qdir / "restore-state.json").write_text(json.dumps({
                "schema": 1, "account_uid": "42",
                "tracks": {"808": {"source_track_id": "808", "artist": "Artist", "title": "Rare Song", "status": "source_not_found"}},
            }), encoding="utf-8")
            api = ExtendedFakeTgApi()
            restored_calls = []
            ctrl = TelegramBotController(
                api, "555",
                config_path=root / "cfg.json", state_path=root / "state.json",
                queue_dir=qdir, library_dir=lib, tg_state_path=root / "tg.json",
                token_path=root / "tok.json", sched_status_path=root / "sched.json",
                candidate_finder=lambda src: [
                    {"platform": "soundcloud", "url": "https://soundcloud.com/a/rare", "title": "Rare Song", "uploader": "Artist", "duration_s": 212.0, "score": 0.91},
                ],
                restore_runner=lambda tid=None, **kw: restored_calls.append((tid, kw)) or (True, "OK"),
                wait_background=True,
            )
            _, card_kb = ctrl.render_track_card("808")
            cbs = [b["callback_data"] for row in card_kb["inline_keyboard"] for b in row]
            self.assertIn("cands:808", cbs)

            ctrl.handle_callback({"id": "c1", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "cands:808"})
            self.assertIn("Ближайшие варианты", api.edited[-1][2])
            self.assertIn("https://soundcloud.com/a/rare", api.edited[-1][2])

            ctrl.handle_callback({"id": "c2", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "pickcand:808:0"})
            self.assertEqual(load_manual_sources(lib)["808"]["url"], "https://soundcloud.com/a/rare")
            self.assertEqual(restored_calls[0][0], "808")
            self.assertTrue(restored_calls[0][1]["apply_writes"])

    def test_queue_pagination_filters_ignored_viewer_history_diagnostics_and_report_send(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            qdir = root / "queue"
            reports = root / "reports"
            qdir.mkdir()
            reports.mkdir()
            (reports / "missing-tracks.html").write_text("<html>report</html>", encoding="utf-8")

            tracks = {}
            for i in range(1, 11):
                tracks[str(i)] = {
                    "source_track_id": str(i),
                    "artist": f"Art{i}",
                    "title": f"Track{i}",
                    "status": "missing_cover" if i <= 2 else "source_not_found",
                }
            for i in range(101, 114):
                tracks[str(i)] = {
                    "source_track_id": str(i),
                    "artist": f"Done{i}",
                    "title": f"Song{i}",
                    "status": "restored",
                    "restored_at": f"2026-12-26T10:{i - 100:02d}:00+00:00",
                }
            tracks["999"] = {
                "source_track_id": "999", "artist": "Skip", "title": "IgnoredTrack",
                "status": "ignored", "ignored_at": "2026-12-25T10:00:00+00:00",
            }
            (qdir / "restore-state.json").write_text(json.dumps({
                "schema": 1, "account_uid": "42", "tracks": tracks,
            }), encoding="utf-8")

            api = ExtendedFakeTgApi()
            ctrl = TelegramBotController(
                api, "555",
                config_path=root / "cfg.json", state_path=root / "state.json",
                queue_dir=qdir, library_dir=root / "lib", tg_state_path=root / "tg.json",
                token_path=root / "tok.json", sched_status_path=root / "sched.json",
                reports_dir=reports,
            )
            # Queue page 0 has pagination + filter buttons + ignored count button.
            q_txt, q_kb = ctrl.render_queue(page=0, filt="all")
            q_cbs = [b["callback_data"] for row in q_kb["inline_keyboard"] for b in row]
            self.assertIn("стр. 1/2", q_txt)
            self.assertIn("queue:all:1", q_cbs)
            self.assertIn("queue:cover:0", q_cbs)
            self.assertIn("ignored:0", q_cbs)

            # Filter by missing_cover shows only 2 tracks.
            cov_txt, _ = ctrl.render_queue(page=0, filt="cover")
            self.assertIn("(2)", cov_txt)

            # History paginates >10 events cleanly.
            h_txt, h_kb = ctrl.render_history(page=0)
            h_cbs = [b["callback_data"] for row in h_kb["inline_keyboard"] for b in row]
            self.assertIn("стр. 1/2", h_txt)
            self.assertIn("history:1", h_cbs)

            # Ignored viewer lists track 999 with unignore button.
            ig_txt, ig_kb = ctrl.render_ignored(page=0)
            ig_cbs = [b["callback_data"] for row in ig_kb["inline_keyboard"] for b in row]
            self.assertIn("Скрытые треки (1)", ig_txt)
            self.assertIn("unignore:999", ig_cbs)

            # Diagnostics screen renders cleanly and send_report sends HTML document.
            with patch("ymexport.os_scheduler.is_scheduler_installed", return_value=True):
                d_txt, _ = ctrl.render_diagnostics()
            self.assertIn("Диагностика Vault", d_txt)
            self.assertIn("yt-dlp", d_txt)

            ctrl.handle_callback({"id": "rep", "message": {"chat": {"id": 555}, "message_id": 1}, "data": "act:send_report"})
            self.assertEqual(len(api.documents), 1)
            self.assertEqual(api.documents[0][1].name, "missing-tracks.html")

    def test_important_notify_level_silences_restored_but_alerts_stuck_tracks(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            creds = root / "tg.json"
            tg_state = root / "tg-state.json"
            save_credentials("tok", "555", creds)
            seed_state_from_ledger({"tracks": {}}, tg_state)

            sent = []
            sender = lambda tok, cid, text, markup=None: sent.append((text, markup)) or True
            cfg_imp = {"telegram_enabled": True, "telegram_notify_level": "important"}

            # Routine restoration -> silent in 'important' mode.
            ledger_ok = {"tracks": {"1": {"source_track_id": "1", "artist": "A", "title": "One", "status": "restored"}}}
            self.assertFalse(notify_restore_changes(ledger_ok, config=cfg_imp, creds_path=creds, state_path=tg_state, sender=sender))
            self.assertEqual(sent, [])

            # Track requiring user intervention (missing_cover) -> alerted even in 'important' mode!
            ledger_stuck = {
                "tracks": {
                    **ledger_ok["tracks"],
                    "2": {"source_track_id": "2", "artist": "B", "title": "Two", "status": "missing_cover"},
                }
            }
            self.assertTrue(notify_restore_changes(ledger_stuck, config=cfg_imp, creds_path=creds, state_path=tg_state, sender=sender))
            self.assertEqual(len(sent), 1)
            self.assertIn("Не удалось восстановить (1)", sent[0][0])
            self.assertNotIn("Восстановлено", sent[0][0])


if __name__ == "__main__":
    unittest.main()
