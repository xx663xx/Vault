import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from ymexport.doctor import check_environment
from ymexport.paths import CATALOG_REPORT_NAME, MISSING_REPORT_NAME, configured_timezone
from ymexport.pipeline import apply_track_restore, load_ledger, run_restore_pipeline
from ymexport.reports import render as render_report
from ymexport.restore import cover_index, media_tool, probe, write_mp3

from tests.test_pipeline import FakeYandexWriteClient


class AuditFixesTests(unittest.TestCase):
    def test_manual_url_quality_rejection_reports_actual_reasons_and_cleans_dir(self):
        try:
            ffmpeg = media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

        client = FakeYandexWriteClient()
        client.probe_responses["950"] = [{"id": "950", "available": False, "error": "no-rights"}]
        state = {
            "updated_at": "2026-12-26T00:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {
                "950": {
                    "status": "unavailable",
                    "metadata": {
                        "title": "Test Track",
                        "artists": ["Test Artist"],
                        "album": "Test Album",
                        "duration_ms": 4000,
                    },
                }
            },
            "events": [
                {
                    "track_id": "950",
                    "kind": "platform_unavailable",
                    "at": "2026-12-26T00:00:00+00:00",
                    "previous_memberships": {"likes": {"title": "Мне нравится", "positions": [1]}},
                }
            ],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "manual"
            out = root / "queue"
            lib.mkdir()
            (lib / "manual-sources.json").write_text(
                json.dumps({"950": "https://soundcloud.com/test/track"}), encoding="utf-8"
            )

            def fake_dl(cand, dl_dir, exp_ms, probe_fn):
                dl_dir.mkdir(parents=True, exist_ok=True)
                target = dl_dir / "source.mp3"
                subprocess.run(
                    [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-b:a", "64k", str(target)],
                    check=True,
                )
                return target, {**cand, "webpage_url": cand["url"], "thumbnail": "", "actual_duration_s": 4.0, "audio_info": probe_fn(target)}

            bad_q = {
                "quality_score": 25.0,
                "acceptable": False,
                "reject_reasons": ["сильный клиппинг (3.20% сэмплов)"],
                "cutoff_hz": 11000,
                "artifact_index": 0.65,
                "stereo_mode": "stereo",
            }
            with patch("ymexport.pipeline.download_external_audio", side_effect=fake_dl), \
                 patch("ymexport.audio_quality.analyze_audio_quality", return_value=bad_q):
                report = run_restore_pipeline(state, lib, out, client, apply_writes=False, notify=lambda *_: None)

            self.assertEqual(report["counts"], {"low_audio_quality": 1})
            ledger = load_ledger(out, "42")
            err = ledger["tracks"]["950"]["last_error"]
            self.assertIn("сильный клиппинг", err)
            self.assertFalse((out / "downloads" / "950").exists())

    def test_write_mp3_handles_rgba_png_cover(self):
        try:
            ffmpeg = media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            wav = root / "in.wav"
            subprocess.run(
                [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3", str(wav)],
                check=True,
            )
            rgba_png = root / "cover.png"
            Image.new("RGBA", (301, 301), (40, 120, 220, 180)).save(rgba_png, format="PNG")
            out_mp3 = root / "out.mp3"
            tags = {"title": "RGBA Test", "artist": "Artist", "album": "Album", "duration_ms": 3000}
            write_mp3(wav, None, rgba_png, out_mp3, tags)
            probed = probe(out_mp3)
            self.assertIsNotNone(cover_index(probed))

    def test_local_sidecar_cover_skips_remote_itunes_and_deezer(self):
        try:
            ffmpeg = media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

        client = FakeYandexWriteClient()
        client.probe_responses["960"] = [{"id": "960", "available": False, "error": "no-rights"}]
        state = {
            "updated_at": "2026-12-26T00:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {
                "960": {
                    "status": "unavailable",
                    "metadata": {
                        "title": "Local Song",
                        "artists": ["Local Artist"],
                        "album": "Local Album",
                        "duration_ms": 3000,
                    },
                }
            },
            "events": [
                {
                    "track_id": "960",
                    "kind": "platform_unavailable",
                    "at": "2026-12-26T00:00:00+00:00",
                    "previous_memberships": {"likes": {"title": "Мне нравится", "positions": [1]}},
                }
            ],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "lib"
            lib.mkdir()
            src = lib / "song.flac"
            subprocess.run(
                [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                 "-metadata", "title=Local Song", "-metadata", "artist=Local Artist",
                 "-metadata", "album=Local Album", str(src)],
                check=True,
            )
            Image.new("RGB", (300, 300), (10, 20, 30)).save(lib / "song.jpg", format="JPEG")

            with patch("ymexport.artwork.itunes_artwork_url", side_effect=AssertionError("must not call iTunes")), \
                 patch("ymexport.artwork.deezer_artwork_url", side_effect=AssertionError("must not call Deezer")):
                report = run_restore_pipeline(state, lib, root / "out", client, apply_writes=False, allow_external=False)
            self.assertEqual(report["counts"], {"ready": 1})

    def test_no_writable_destinations_sets_explicit_status(self):
        client = FakeYandexWriteClient()
        client.tracks["555"] = {"id": "555", "available": True}
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            entry = {
                "source_track_id": "970",
                "title": "Song",
                "artist": "Artist",
                "strategy": "yandex_catalog",
                "copy_track_id": "555",
                "copy_album_id": "",
                "destinations": {
                    "42:999": {"id": "42:999", "kind": "owned_playlist", "title": "Gone", "status": "pending"},
                },
            }
            ledger = {"schema": 1, "account_uid": "42", "tracks": {"970": entry}, "test_runs": {}}
            res = apply_track_restore(client, "42", entry, ledger, out, notify=lambda *_: None)
            self.assertEqual(res["status"], "no_writable_destinations")
            self.assertTrue(res["last_error"])

    def test_configured_timezone_and_report_english_links(self):
        with TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "restore-config.json"
            cfg.write_text(json.dumps({"timezone": "Europe/Moscow"}), encoding="utf-8")
            tz, label = configured_timezone(cfg)
            self.assertEqual(label, "Europe/Moscow")

            state = {
                "updated_at": "2026-12-26T12:00:00+00:00",
                "collections": [],
                "tracks": {},
                "events": [],
            }
            page = render_report(state, problems=False, tz=tz, tz_label=label)
            self.assertIn(CATALOG_REPORT_NAME, page)
            self.assertIn(MISSING_REPORT_NAME, page)
            self.assertIn("Europe/Moscow", page)
            self.assertNotIn("Иркутск", page)

    def test_doctor_runs_cleanly(self):
        _, lines = check_environment(check_auth=False)
        self.assertTrue(any("Python" in line for line in lines))
        self.assertTrue(any("Часовой пояс" in line for line in lines))


if __name__ == "__main__":
    unittest.main()


class InteractiveFeaturesTests(unittest.TestCase):
    def test_scheduler_execute_on_temp_project_never_sends_real_telegram_alert(self):
        from datetime import datetime
        from types import SimpleNamespace
        from zoneinfo import ZoneInfo
        from ymexport.scheduler import execute

        zone = ZoneInfo("Europe/Moscow")
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            runner = lambda *a, **kw: SimpleNamespace(returncode=41)
            notifier = lambda *a, **kw: True
            with patch("ymexport.telegram_notify.send_telegram_message",
                       side_effect=AssertionError("Must not send real Telegram alert from temp project!")):
                rc = execute(project, force=True, clock=lambda: datetime(2026, 12, 26, 18, 5, tzinfo=zone),
                             runner=runner, notifier=notifier)
            self.assertEqual(rc, 41)

    def test_html_report_has_interactive_search_playlist_filter_and_copy_id(self):
        state = {
            "updated_at": "2026-12-26T12:00:00+00:00",
            "collections": [
                {"id": "likes", "title": "Мне нравится"},
                {"id": "42:10", "title": "Ночной"},
            ],
            "tracks": {
                "101": {
                    "status": "unavailable",
                    "platform_loss": True,
                    "first_platform_loss": "2026-12-25T10:00:00+00:00",
                    "memberships": {},
                    "historical_memberships": {
                        "likes": {"title": "Мне нравится", "positions": [1]},
                        "42:10": {"title": "Ночной", "positions": [3]},
                    },
                    "metadata": {"title": "Deep Song", "artists": ["Artist"], "album": "Alb"},
                }
            },
            "events": [],
        }
        page = render_report(state, problems=True)
        self.assertIn('id="filter-search"', page)
        self.assertIn('id="filter-playlist"', page)
        self.assertIn('<option value="Ночной">Ночной</option>', page)
        self.assertIn('data-copy-id="101"', page)
        self.assertIn("script-src 'unsafe-inline'", page)

    def test_existing_unavailable_tracks_are_listed_and_restorable_by_opt_in(self):
        from ymexport.pipeline import list_existing_unavailable

        client = FakeYandexWriteClient()
        client.probe_responses["888"] = [{"id": "888", "available": False, "error": "no-rights"}]
        client.tracks["999"] = {"id": "999", "available": True, "title": "Old Gray", "artists": [{"name": "Band"}]}
        client.search_results = [{
            "id": "999", "available": True, "title": "Old Gray",
            "artists": [{"name": "Band"}], "albums": [{"id": 12, "title": "Alb"}], "durationMs": 180000,
        }]
        state = {
            "updated_at": "2026-12-26T10:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {
                "888": {
                    "status": "unavailable",
                    "platform_loss": False,
                    "memberships": {"likes": {"title": "Мне нравится", "positions": [4]}},
                    "historical_memberships": {"likes": {"title": "Мне нравится", "positions": [4]}},
                    "metadata": {"title": "Old Gray", "artists": ["Band"], "album": "Alb", "duration_ms": 180000},
                }
            },
            "events": [],
        }
        existing = list_existing_unavailable(state)
        self.assertEqual([t["track_id"] for t in existing], ["888"])

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Default run ignores pre-existing gray tracks (safe!).
            r_default = run_restore_pipeline(state, root / "lib", root / "out", client, apply_writes=True, allow_external=False)
            self.assertEqual(r_default["counts"], {})

            # Explicit --track-id restores the pre-existing gray track!
            r_explicit = run_restore_pipeline(
                state, root / "lib", root / "out", client,
                apply_writes=True, allow_external=False, only_track_id="888",
            )
            self.assertEqual(r_explicit["counts"], {"restored": 1})
            self.assertEqual(client.likes[0]["id"], "999")

    def test_telegram_bot_inline_settings_manual_links_and_auth_guard(self):
        from ymexport.pipeline import load_manual_sources, load_restore_config
        from ymexport.telegram_bot import TelegramBotController

        class FakeTgApi:
            def __init__(self):
                self.sent = []
                self.edited = []
                self.answers = []
                self.audios = []

            def send_message(self, chat_id, text, reply_markup=None):
                self.sent.append((str(chat_id), text, reply_markup))
                return True

            def edit_message(self, chat_id, message_id, text, reply_markup=None):
                self.edited.append((str(chat_id), int(message_id), text, reply_markup))
                return True

            def answer_callback(self, callback_id, text=""):
                self.answers.append((callback_id, text))
                return True

            def send_audio(self, chat_id, audio_path, **kwargs):
                self.audios.append((str(chat_id), Path(audio_path), kwargs))
                return True

            def download_file(self, file_id, dest_dir, filename_stem, default_ext=".mp3"):
                dest_dir.mkdir(parents=True, exist_ok=True)
                p = dest_dir / f"{filename_stem}{default_ext}"
                p.write_bytes(b"ID3fake-audio-payload")
                return p

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "restore-config.json"
            state_path = root / "state.json"
            queue_dir = root / "queue"
            lib_dir = root / "manual"
            tg_state = root / "tg-state.json"
            tok_path = root / "token.json"
            sched_path = root / "sched.json"
            tok_path.write_text(json.dumps({"access_token": "tok"}), encoding="utf-8")
            state_path.write_text(json.dumps({
                "account_uid": "42",
                "tracks": {
                    "777": {
                        "status": "unavailable",
                        "memberships": {"likes": {"title": "Мне нравится", "positions": [1]}},
                        "metadata": {"title": "Old Song", "artists": ["Singer"]},
                    },
                    "12345": {"status": "unavailable", "metadata": {"title": "Track A", "artists": ["A"]}},
                    "67890": {"status": "unavailable", "metadata": {"title": "Track B", "artists": ["B"]}},
                    "24680": {"status": "unavailable", "metadata": {"title": "Track C", "artists": ["C"]}},
                },
                "events": [],
            }), encoding="utf-8")

            sync_calls = []
            api = FakeTgApi()
            ctrl = TelegramBotController(
                api, "555",
                config_path=cfg_path, state_path=state_path, queue_dir=queue_dir,
                library_dir=lib_dir, tg_state_path=tg_state, token_path=tok_path,
                sched_status_path=sched_path,
                update_runner=lambda: (True, "OK-UPDATE"),
                restore_runner=lambda tid=None: (True, f"OK-RESTORE:{tid}"),
                scheduler_sync_fn=lambda: sync_calls.append(True) or True,
            )

            # 1. Stranger chat_id is strictly ignored!
            ctrl.process_updates([
                {"update_id": 1, "message": {"chat": {"id": 999}, "text": "/start"}},
                {"update_id": 2, "callback_query": {"id": "c0", "message": {"chat": {"id": 999}, "message_id": 1}, "data": "set:toggle:auto_restore_real_playlists"}},
            ])
            self.assertEqual(api.sent, [])
            self.assertFalse(load_restore_config(cfg_path)["auto_restore_real_playlists"])

            # 2. Owner taps /start -> receives inline menu, toggles settings, and syncs OS scheduler!
            ctrl.process_updates([
                {"update_id": 3, "message": {"chat": {"id": 555}, "text": "/start"}},
                {"update_id": 4, "callback_query": {"id": "c1", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "set:toggle:auto_restore_real_playlists"}},
                {"update_id": 5, "callback_query": {"id": "c2", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "set:hour:20"}},
                {"update_id": 6, "callback_query": {"id": "c3", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "set:tz:2"}},
                {"update_id": 7, "callback_query": {"id": "c4", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "set:cycle:cookies"}},
            ])
            cfg = load_restore_config(cfg_path)
            self.assertTrue(cfg["auto_restore_real_playlists"])
            self.assertEqual(cfg["schedule_hour"], 20)
            self.assertEqual(cfg["timezone"], "Europe/Moscow")
            self.assertEqual(cfg["youtube_cookies_browser"], "chrome")
            self.assertEqual(len(sync_calls), 2)
            self.assertEqual(len(api.edited), 4)

            # 3. Manual link via button pick + URL, reply with "force", AND forwarded audio file!
            ctrl.process_updates([
                {"update_id": 8, "callback_query": {"id": "c5", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "linkpick:12345"}},
                {"update_id": 9, "message": {"chat": {"id": 555}, "text": "https://soundcloud.com/a/b"}},
                {"update_id": 10, "message": {
                    "chat": {"id": 555},
                    "text": "https://youtu.be/xyz123 force",
                    "reply_to_message": {"text": "• Artist – Song (ID 67890)"},
                }},
                {"update_id": 11, "message": {
                    "chat": {"id": 555},
                    "audio": {"file_id": "file-abc", "file_name": "rare.mp3"},
                    "caption": "ID 24680",
                }},
            ])
            manual = load_manual_sources(lib_dir)
            self.assertEqual(manual["12345"]["url"], "https://soundcloud.com/a/b")
            self.assertFalse(manual["12345"]["skip_quality_check"])
            self.assertEqual(manual["67890"]["url"], "https://youtu.be/xyz123")
            self.assertTrue(manual["67890"]["skip_quality_check"])
            self.assertTrue(Path(manual["24680"]["file"]).is_file())
            self.assertTrue(manual["24680"]["skip_quality_check"])

            # 4. Replaying old update_id <= 11 is ignored (idempotent offset).
            before_sent = len(api.sent)
            ctrl.process_updates([{"update_id": 11, "message": {"chat": {"id": 555}, "text": "/start"}}])
            self.assertEqual(len(api.sent), before_sent)

            # 5. Previously unavailable tracks screen renders track 777 and restore-all button.
            ctrl.process_updates([
                {"update_id": 12, "callback_query": {"id": "c6", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "gray:0"}},
            ])
            last_text, last_kb = api.edited[-1][2], api.edited[-1][3]
            self.assertIn("Ранее пропавшие треки", last_text)
            callbacks = [btn["callback_data"] for row in last_kb["inline_keyboard"] for btn in row]
            self.assertIn("graypick:777", callbacks)
            self.assertIn("gray_all_confirm", callbacks)

            # Confirm and trigger restore-all in background.
            bulk_done = __import__("threading").Event()
            bulk_called = []

            def fake_restore(tid=None, *, include_existing=False):
                bulk_called.append((tid, include_existing))
                bulk_done.set()
                return True, "BULK-OK"

            ctrl.restore_runner = fake_restore
            ctrl.handle_callback({"id": "c6b", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "gray_all_confirm"})
            self.assertIn("Восстановить все ранее пропавшие треки", api.edited[-1][2])
            ctrl.handle_callback({"id": "c6c", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "act:restore_gray_all"})
            self.assertTrue(bulk_done.wait(timeout=3.0))
            self.assertEqual(bulk_called, [(None, True)])

            # 6. Redesigned home screen is concise (no track count clutter, shows human status & next time).
            (root / "last-run.json").write_text(json.dumps({
                "updated_at": "2026-12-26T09:03:15+00:00",
                "counts": {"present": 2917, "unavailable": 30},
                "new_events": 1,
            }), encoding="utf-8")
            from datetime import datetime
            from zoneinfo import ZoneInfo
            ctrl.clock = lambda: datetime(2026, 12, 26, 15, 0, tzinfo=ZoneInfo("Europe/Moscow"))
            home_text, _ = ctrl.render_home()
            self.assertIn("Все треки на месте", home_text)
            self.assertIn("следующая сегодня в <b>20:00</b>", home_text)
            self.assertNotIn("2 917", home_text)
            self.assertNotIn("Новых изменений", home_text)
            ctrl.clock = lambda: datetime(2026, 12, 26, 21, 0, tzinfo=ZoneInfo("Europe/Moscow"))
            home_after, _ = ctrl.render_home()
            self.assertIn("следующая завтра в <b>20:00</b>", home_after)

            # 7. Preview audition, approval, ignore/unignore, and history screen.
            preview_mp3 = queue_dir / "previews" / "333.mp3"
            preview_mp3.parent.mkdir(parents=True, exist_ok=True)
            preview_mp3.write_bytes(b"ID3preview")
            (queue_dir / "restore-state.json").write_text(json.dumps({
                "schema": 1,
                "account_uid": "42",
                "tracks": {
                    "333": {
                        "source_track_id": "333",
                        "artist": "DJ",
                        "title": "Rare Cut",
                        "status": "low_audio_quality",
                        "preview_file": str(preview_mp3),
                        "audio_quality": {"quality_score": 41.0},
                        "last_error": "низкое качество",
                    },
                    "444": {
                        "source_track_id": "444",
                        "artist": "Band",
                        "title": "Back Again",
                        "status": "restored",
                        "source_origin": "soundcloud",
                        "restored_at": "2026-12-26T09:00:00+00:00",
                    },
                },
            }), encoding="utf-8")
            ctrl.process_updates([
                {"update_id": 13, "callback_query": {"id": "c7", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "send_preview:333"}},
                {"update_id": 14, "callback_query": {"id": "c8", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "approve_preview:333"}},
                {"update_id": 15, "callback_query": {"id": "c9", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "ignore:333"}},
                {"update_id": 16, "callback_query": {"id": "c10", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "menu:history"}},
            ])
            self.assertEqual(len(api.audios), 1)
            self.assertEqual(load_manual_sources(lib_dir)["333"]["file"], str(preview_mp3.resolve()))
            self.assertEqual(json.loads((queue_dir / "restore-state.json").read_text(encoding="utf-8"))["tracks"]["333"]["status"], "ignored")
            self.assertIn("Band – Back Again", api.edited[-1][2])

            # 8. Yandex login right from Telegram sends clickable URL button and updates token!
            done_evt = __import__("threading").Event()

            def fake_poll(code):
                return "new-yandex-oauth-token"

            ctrl_login = TelegramBotController(
                api, "555",
                config_path=cfg_path, state_path=state_path, queue_dir=queue_dir,
                library_dir=lib_dir, tg_state_path=tg_state, token_path=tok_path,
                sched_status_path=sched_path,
                login_starter=lambda: {"device_code": "dc", "user_code": "ABCD-1234", "verification_url": "https://ya.ru/device", "expires_in": 300},
                login_poller=fake_poll,
            )
            with patch("ymexport.telegram_bot.Yandex.result", return_value={"account": {"uid": 42, "login": "tester"}}):
                ctrl_login.handle_callback({"id": "c11", "message": {"chat": {"id": 555}, "message_id": 10}, "data": "act:yandex_login"})
                # Wait briefly for daemon thread to finish saving token.
                for _ in range(30):
                    if json.loads(tok_path.read_text(encoding="utf-8")).get("access_token") == "new-yandex-oauth-token":
                        done_evt.set()
                        break
                    __import__("time").sleep(0.05)
            self.assertTrue(done_evt.is_set())
            self.assertTrue(any("ABCD-1234" in text for _, text, _ in api.sent))

    def test_poll_once_skips_cleanly_when_live_bot_holds_lock(self):
        from ymexport.platform_utils import file_lock
        from ymexport.telegram_bot import poll_once

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            creds = root / "tg.json"
            creds.write_text(json.dumps({"bot_token": "tok", "chat_id": "555"}), encoding="utf-8")
            tg_state = root / "tg-state.json"
            with file_lock(root / ".telegram-bot.lock"):
                with patch("ymexport.telegram_bot.TelegramApi.get_updates",
                           side_effect=AssertionError("Must not poll while lock is held!")):
                    self.assertEqual(
                        poll_once(config={"telegram_enabled": True}, creds_path=creds, tg_state_path=tg_state),
                        0,
                    )

    def test_pipeline_skips_ignored_track_and_restores_manual_file(self):
        try:
            ffmpeg = media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

        client = FakeYandexWriteClient()
        client.probe_responses["980"] = [{"id": "980", "available": False, "error": "no-rights"}]
        client.probe_responses["981"] = [{"id": "981", "available": False, "error": "no-rights"}]
        state = {
            "updated_at": "2026-12-26T00:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {
                "980": {"status": "unavailable", "metadata": {"title": "Ignored", "artists": ["A"], "album": "Alb", "duration_ms": 5000}},
                "981": {"status": "unavailable", "metadata": {"title": "Manual", "artists": ["B"], "album": "Alb", "duration_ms": 5000}},
            },
            "events": [
                {"track_id": "980", "kind": "platform_unavailable", "at": "2026-12-26T00:00:00+00:00",
                 "previous_memberships": {"likes": {"title": "Мне нравится", "positions": [1]}}},
                {"track_id": "981", "kind": "platform_unavailable", "at": "2026-12-26T00:00:00+00:00",
                 "previous_memberships": {"likes": {"title": "Мне нравится", "positions": [2]}}},
            ],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "manual"
            out = root / "queue"
            lib.mkdir()
            out.mkdir()
            # Pre-mark 980 as ignored in ledger.
            (out / "restore-state.json").write_text(json.dumps({
                "schema": 1, "account_uid": "42",
                "tracks": {"980": {"source_track_id": "980", "status": "ignored"}},
                "test_runs": {},
            }), encoding="utf-8")
            # Bind a raw audio file (with wrong/empty tags) for 981 via manual-sources.json!
            raw_mp3 = lib / "telegram_981.mp3"
            subprocess.run(
                [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-b:a", "192k", str(raw_mp3)],
                check=True,
            )
            cover = root / "cover.jpg"
            Image.new("RGB", (300, 300), (20, 40, 80)).save(cover, format="JPEG")
            (lib / "manual-sources.json").write_text(json.dumps({
                "981": {"file": str(raw_mp3), "skip_quality_check": True},
            }), encoding="utf-8")

            with patch("ymexport.pipeline.resolve_artwork", return_value=(cover, "itunes")):
                report = run_restore_pipeline(state, lib, out, client, apply_writes=True, allow_external=False, notify=lambda *_: None)
            self.assertEqual(report["counts"], {"ignored": 1, "restored": 1})
            self.assertEqual(client.upload_calls, 1)

    def test_existing_unavailable_filters_manual_ugc_copies_but_keeps_different_versions(self):
        from ymexport.pipeline import list_existing_unavailable

        state = {
            "account_uid": "42",
            "tracks": {
                # 1. Unavailable track that user already manually uploaded as UGC (with translit filename & truncated tag)
                "100": {
                    "status": "unavailable",
                    "memberships": {"likes": {"title": "Мне нравится", "positions": [1]}},
                    "metadata": {"title": "Тулула", "artists": ["Чинана"], "album": "Alb"},
                },
                "ugc-100": {
                    "status": "present",
                    "memberships": {"likes": {"title": "Мне нравится", "positions": [2]}},
                    "metadata": {
                        "title": "Тула",
                        "artists": ["Чинана"],
                        "filename": "Chinana - Tulula (mp3cut.net).mp3",
                        "is_upload": True,
                    },
                },
                # 2. Unavailable remix must NOT be falsely matched against official non-remix original
                "200": {
                    "status": "unavailable",
                    "memberships": {"likes": {"title": "Мне нравится", "positions": [3]}},
                    "metadata": {"title": "Он мой plug", "version": "Club Remix", "artists": ["ArtistA", "ArtistB"]},
                },
                "201": {
                    "status": "present",
                    "memberships": {"likes": {"title": "Мне нравится", "positions": [4]}},
                    "metadata": {"title": "Он мой plug", "version": "", "artists": ["ArtistA", "ArtistC"]},
                },
                # 3. Unavailable track with no copy anywhere -> must stay in list
                "300": {
                    "status": "unavailable",
                    "memberships": {"likes": {"title": "Мне нравится", "positions": [5]}},
                    "metadata": {"title": "Rare Song", "artists": ["Nobody"]},
                },
            },
            "events": [],
        }
        items = list_existing_unavailable(state)
        ids = {t["track_id"] for t in items}
        self.assertNotIn("100", ids)
        self.assertIn("200", ids)
        self.assertIn("300", ids)
