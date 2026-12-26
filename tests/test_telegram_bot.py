import io
import json
import threading
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ymexport.pipeline import load_manual_sources, load_restore_config
from ymexport.telegram_bot import (
    TelegramApi,
    TelegramApiError,
    TelegramBotController,
    _extract_track_id_from_text,
    _parse_manual_link_text,
    poll_once,
    run_bot_loop,
)
from ymexport.telegram_notify import (
    check_silence_alert,
    detect_chat_info,
    effective_notify_level,
    notify_critical_error,
    notify_restore_changes,
    save_credentials,
    seed_state_from_ledger,
)


class FakeTgApi:
    def __init__(self):
        self.sent = []
        self.edited = []
        self.answers = []
        self.audios = []
        self._next_mid = 100

    def send_message_returning_id(self, chat_id, text, reply_markup=None):
        self._next_mid += 1
        self.sent.append((str(chat_id), text, reply_markup, self._next_mid))
        return self._next_mid

    def send_message(self, chat_id, text, reply_markup=None):
        self.send_message_returning_id(chat_id, text, reply_markup)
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

    def download_file(self, file_id, dest_dir, filename_stem, default_ext=".mp3", **kwargs):
        dest_dir.mkdir(parents=True, exist_ok=True)
        p = dest_dir / f"{filename_stem}{default_ext}"
        p.write_bytes(b"\xff\xd8\xff" if default_ext in (".jpg", ".jpeg") else b"ID3audio")
        return p


class TelegramBotTests(unittest.TestCase):
    def test_selected_track_beats_caption_numbers_and_unknown_ids_are_rejected(self):
        known = {"777001", "888002"}
        # Selected track wins over '2024' and '320' in forwarded music channel caption.
        tid = _extract_track_id_from_text(
            "Новинки 2024 #1234 320 kbps",
            default_track_id="777001",
            known_ids=known,
        )
        self.assertEqual(tid, "777001")

        # Without selected track, '2024' is NOT in known_ids -> rejected (empty string).
        self.assertEqual(_extract_track_id_from_text("Новинки 2024 320 kbps", known_ids=known), "")
        # Known ID in caption or explicit ID matches cleanly.
        self.assertEqual(_extract_track_id_from_text("ID 888002", known_ids=known), "888002")
        self.assertEqual(_extract_track_id_from_text("Трек 888002", known_ids=known), "888002")

        # Link parser prioritizes selected track over numbers before URL.
        parsed = _parse_manual_link_text(
            "2024 https://soundcloud.com/a/b",
            default_track_id="777001",
            known_ids=known,
        )
        self.assertEqual(parsed, ("777001", "https://soundcloud.com/a/b", False))

    def test_forwarded_audio_rejects_unknown_id_and_binds_selected_track(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.json"
            state_path.write_text(json.dumps({
                "account_uid": "42",
                "tracks": {"777001": {"status": "unavailable", "metadata": {"title": "Song", "artists": ["A"]}}},
            }), encoding="utf-8")
            api = FakeTgApi()
            ctrl = TelegramBotController(
                api, "555",
                config_path=root / "cfg.json",
                state_path=state_path,
                queue_dir=root / "queue",
                library_dir=root / "lib",
                tg_state_path=root / "tg.json",
                token_path=root / "tok.json",
                sched_status_path=root / "sched.json",
            )
            # 1. Forwarded audio with '2024' and no selected track -> must NOT bind to 2024!
            ctrl.handle_message({
                "chat": {"id": 555},
                "audio": {"file_id": "f1", "file_name": "hit.mp3"},
                "caption": "Новинки 2024 320 kbps",
            })
            self.assertEqual(load_manual_sources(root / "lib"), {})
            self.assertIn("Не понятно", api.sent[-1][1])

            # 2. User selects 777001 then forwards same audio with '2024' -> binds to 777001!
            ctrl.handle_callback({
                "id": "c1",
                "message": {"chat": {"id": 555}, "message_id": 1},
                "data": "linkpick:777001",
            })
            ctrl.handle_message({
                "chat": {"id": 555},
                "audio": {"file_id": "f1", "file_name": "hit.mp3"},
                "caption": "Новинки 2024 320 kbps",
            })
            manual = load_manual_sources(root / "lib")
            self.assertIn("777001", manual)
            self.assertNotIn("2024", manual)

    def test_photo_cover_auto_binds_to_single_missing_cover_track_and_preserves_audio_source(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            qdir = root / "queue"
            lib = root / "lib"
            qdir.mkdir()
            (root / "state.json").write_text(json.dumps({
                "account_uid": "42",
                "tracks": {
                    "131681700": {"status": "unavailable", "metadata": {"title": "THE TRUTH", "artists": ["BERRYMANE"]}},
                },
            }), encoding="utf-8")
            (qdir / "restore-state.json").write_text(json.dumps({
                "schema": 1,
                "account_uid": "42",
                "tracks": {
                    "131681700": {
                        "source_track_id": "131681700",
                        "artist": "BERRYMANE",
                        "title": "THE TRUTH",
                        "status": "missing_cover",
                        "last_error": "Не удалось найти обложку исходного релиза.",
                    }
                },
            }), encoding="utf-8")
            lib.mkdir()
            (lib / "manual-sources.json").write_text(
                json.dumps({"131681700": "https://soundcloud.com/berry/truth"}), encoding="utf-8"
            )

            api = FakeTgApi()
            ctrl = TelegramBotController(
                api, "555",
                config_path=root / "cfg.json",
                state_path=root / "state.json",
                queue_dir=qdir,
                library_dir=lib,
                tg_state_path=root / "tg.json",
                token_path=root / "tok.json",
                sched_status_path=root / "sched.json",
            )
            # Track card shows 'Отправить обложку' button for missing_cover status.
            _, card_kb = ctrl.render_track_card("131681700")
            cbs = [b["callback_data"] for row in card_kb["inline_keyboard"] for b in row]
            self.assertIn("coverpick:131681700", cbs)

            # User sends photo directly without tapping any button -> auto-binds to the single missing_cover track!
            ctrl.handle_message({
                "chat": {"id": 555},
                "photo": [
                    {"file_id": "small", "width": 100, "height": 100, "file_size": 5000},
                    {"file_id": "large", "width": 1000, "height": 1000, "file_size": 80000},
                ],
            })
            manual = load_manual_sources(lib)
            self.assertEqual(manual["131681700"]["url"], "https://soundcloud.com/berry/truth")
            self.assertTrue(Path(manual["131681700"]["cover_file"]).is_file())
            self.assertIn("Обложка принята", api.sent[-1][1])

    def test_approve_preview_prefers_original_source_file_over_192k_preview(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            qdir = root / "queue"
            lib = root / "lib"
            pdir = qdir / "previews"
            pdir.mkdir(parents=True)
            preview_mp3 = pdir / "501.mp3"
            orig_opus = pdir / "501.orig.opus"
            preview_mp3.write_bytes(b"192k-mp3")
            orig_opus.write_bytes(b"original-opus-bytes")
            (qdir / "restore-state.json").write_text(json.dumps({
                "schema": 1,
                "account_uid": "42",
                "tracks": {
                    "501": {
                        "source_track_id": "501",
                        "status": "low_audio_quality",
                        "preview_file": str(preview_mp3),
                        "preview_source_file": str(orig_opus),
                    }
                },
            }), encoding="utf-8")

            api = FakeTgApi()
            called = []
            ctrl = TelegramBotController(
                api, "555",
                config_path=root / "cfg.json",
                state_path=root / "state.json",
                queue_dir=qdir,
                library_dir=lib,
                tg_state_path=root / "tg.json",
                token_path=root / "tok.json",
                sched_status_path=root / "sched.json",
                restore_runner=lambda tid=None, **kw: called.append((tid, kw)) or (True, "OK"),
                wait_background=True,
            )
            ctrl.handle_callback({
                "id": "c1",
                "message": {"chat": {"id": 555}, "message_id": 10},
                "data": "approve_preview:501",
            })
            self.assertEqual(load_manual_sources(lib)["501"]["file"], str(orig_opus.resolve()))
            self.assertEqual(called[0][0], "501")
            self.assertTrue(called[0][1]["apply_writes"])

    def test_single_progress_message_busy_guard_stale_button_and_time_arrows(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = FakeTgApi()
            gate = threading.Event()
            started = threading.Event()

            def slow_update():
                started.set()
                gate.wait(timeout=2.0)
                return True, "✅ Готово: новых пропаж 0."

            ctrl = TelegramBotController(
                api, "555",
                config_path=root / "cfg.json",
                state_path=root / "state.json",
                queue_dir=root / "queue",
                library_dir=root / "lib",
                tg_state_path=root / "tg.json",
                token_path=root / "tok.json",
                sched_status_path=root / "sched.json",
                update_runner=slow_update,
                scheduler_sync_fn=lambda: False,
            )
            # Trigger update on message 42 -> edits message 42 to progress, then blocks concurrent click.
            ctrl.handle_callback({"id": "u1", "message": {"chat": {"id": 555}, "message_id": 42}, "data": "act:update"})
            self.assertTrue(started.wait(timeout=2.0))
            self.assertEqual(api.edited[-1][1], 42)
            self.assertIn("⏳", api.edited[-1][2])

            # Second click while running gets immediate busy toast, no duplicate run!
            ctrl.handle_callback({"id": "u2", "message": {"chat": {"id": 555}, "message_id": 42}, "data": "act:update"})
            self.assertIn("уже выполняется", api.answers[-1][1])

            gate.set()
            for _ in range(40):
                if len(api.edited) >= 2:
                    break
                import time
                time.sleep(0.05)
            # Final result edited into the SAME message 42!
            self.assertEqual(api.edited[-1][1], 42)
            self.assertIn("Готово", api.edited[-1][2])

            # Time arrows ±1h wrap cleanly around 24h.
            ctrl.handle_callback({"id": "t1", "message": {"chat": {"id": 555}, "message_id": 42}, "data": "set:hour_delta:1"})
            self.assertEqual(load_restore_config(root / "cfg.json")["schedule_hour"], 19)
            ctrl.handle_callback({"id": "t2", "message": {"chat": {"id": 555}, "message_id": 42}, "data": "set:hour_delta:-1"})
            self.assertEqual(load_restore_config(root / "cfg.json")["schedule_hour"], 18)

            # Unknown / stale callback gets answered with friendly toast and opens menu.
            ctrl.handle_callback({"id": "old", "message": {"chat": {"id": 555}, "message_id": 42}, "data": "legacy:unknown_btn"})
            self.assertIn("устарела", api.answers[-1][1])

            # Live progress callback updates the SAME message with progress bar and stage.
            def restore_with_progress(tid=None, *, progress_cb=None, **kw):
                progress_cb({
                    "kind": "restore",
                    "index": 1,
                    "total": 2,
                    "track": "Private Caller – You",
                    "stage": "🌐 Ищу на SoundCloud, YouTube и Bandcamp…",
                    "restored": [],
                    "ready": [],
                    "failed": [],
                })
                progress_cb({
                    "kind": "restore",
                    "index": 2,
                    "total": 2,
                    "track": "Вирус – Ты меня не ищи",
                    "stage": "✅ Готово",
                    "restored": ["Private Caller – You", "Вирус – Ты меня не ищи"],
                    "ready": [],
                    "failed": [],
                })
                return True, "✅ Восстановлено: 2"

            ctrl.wait_background = True
            ctrl.restore_runner = restore_with_progress
            before_edits = len(api.edited)
            ctrl.handle_callback({"id": "r1", "message": {"chat": {"id": 555}, "message_id": 42}, "data": "act:restore"})
            new_edits = [txt for _, mid, txt, _ in api.edited[before_edits:] if mid == 42]
            self.assertTrue(any("Трек 1 из 2" in txt and "Private Caller – You" in txt for txt in new_edits))
            self.assertTrue(any("<code>▓▓▓▓▓▓▓▓▓▓</code> 100%" in txt for txt in new_edits))
            self.assertIn("Восстановлено: 2", new_edits[-1])

    def test_telegram_api_handles_not_modified_and_loop_exits_on_401_and_409(self):
        api = TelegramApi("tok")
        err_400 = urllib.error.HTTPError(
            "https://api.telegram.org/bot/editMessageText",
            400,
            "Bad Request",
            {},
            io.BytesIO(json.dumps({"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}).encode()),
        )
        with patch("urllib.request.urlopen", side_effect=err_400):
            self.assertTrue(api.edit_message("555", 10, "same text"))

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            creds = root / "tg.json"
            save_credentials("revoked-token", "555", creds)
            for code in (401, 409):
                with patch.object(TelegramApi, "set_commands", return_value=True), \
                     patch.object(TelegramApi, "get_updates", side_effect=TelegramApiError("err", status=code)):
                    rc = run_bot_loop(
                        creds_path=creds,
                        tg_state_path=root / "tg-state.json",
                        config_path=root / "cfg.json",
                        state_path=root / "state.json",
                        queue_dir=root / "queue",
                        library_dir=root / "lib",
                        send_welcome=False,
                    )
                    self.assertEqual(rc, 0)

    def test_poll_once_inside_monitor_skips_nested_update_and_waits_for_login(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = FakeTgApi()
            update_called = []
            ctrl = TelegramBotController(
                api, "555",
                config_path=root / "cfg.json",
                state_path=root / "state.json",
                queue_dir=root / "queue",
                library_dir=root / "lib",
                tg_state_path=root / "tg.json",
                token_path=root / "tok.json",
                sched_status_path=root / "sched.json",
                update_runner=lambda: update_called.append(True) or (True, "OK"),
                inside_monitor=True,
                wait_background=True,
            )
            ctrl.handle_callback({"id": "u1", "message": {"chat": {"id": 555}, "message_id": 1}, "data": "act:update"})
            ctrl.handle_message({"chat": {"id": 555}, "text": "/update"})
            self.assertEqual(update_called, [])

            # Synchronous login in wait_background=True mode completes before returning!
            ctrl_login = TelegramBotController(
                api, "555",
                config_path=root / "cfg.json",
                state_path=root / "state.json",
                queue_dir=root / "queue",
                library_dir=root / "lib",
                tg_state_path=root / "tg.json",
                token_path=root / "tok.json",
                sched_status_path=root / "sched.json",
                login_starter=lambda: {"device_code": "d", "user_code": "XYZ", "verification_url": "https://ya.ru/device", "expires_in": 300},
                login_poller=lambda code: "fresh-token",
                wait_background=True,
            )
            with patch("ymexport.telegram_bot.Yandex.result", return_value={"account": {"uid": 42, "login": "u"}}):
                ctrl_login.handle_callback({"id": "l1", "message": {"chat": {"id": 555}, "message_id": 1}, "data": "act:yandex_login"})
            self.assertEqual(json.loads((root / "tok.json").read_text(encoding="utf-8"))["access_token"], "fresh-token")

    def test_notify_levels_silence_alert_and_detect_chat_info(self):
        self.assertEqual(effective_notify_level({"telegram_enabled": True, "telegram_notify_level": "important"}), "important")
        self.assertEqual(effective_notify_level({"telegram_enabled": False}), "off")
        self.assertEqual(effective_notify_level({"telegram_enabled": True}), "all")

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            creds = root / "tg.json"
            tg_state = root / "tg-state.json"
            last_run = root / "last-run.json"
            save_credentials("tok", "555", creds)
            seed_state_from_ledger({"tracks": {}}, tg_state)

            sent = []
            sender = lambda tok, cid, text, markup=None: sent.append((text, markup)) or True

            # 'important' level suppresses regular delta updates, but STILL delivers token_expired & 72h silence alert!
            cfg_imp = {"telegram_enabled": True, "telegram_notify_level": "important"}
            ledger = {"tracks": {"1": {"source_track_id": "1", "artist": "A", "title": "T", "status": "restored"}}}
            self.assertFalse(notify_restore_changes(ledger, config=cfg_imp, creds_path=creds, state_path=tg_state, sender=sender))
            self.assertEqual(sent, [])

            self.assertTrue(notify_critical_error("token_expired", "Токен истек", config=cfg_imp, creds_path=creds, state_path=tg_state, sender=sender))
            self.assertEqual(len(sent), 1)
            self.assertIsNotNone(sent[0][1])

            old_dt = datetime.now(timezone.utc) - timedelta(hours=80)
            last_run.write_text(json.dumps({"updated_at": old_dt.isoformat()}), encoding="utf-8")
            self.assertTrue(check_silence_alert(last_run_path=last_run, config=cfg_imp, creds_path=creds, state_path=tg_state, sender=sender))
            self.assertEqual(len(sent), 2)
            self.assertIn("Успешной проверки медиатеки не было", sent[1][0])

        fake_resp = io.BytesIO(json.dumps({
            "ok": True,
            "result": [{"message": {"chat": {"id": 98765, "first_name": "Ivan", "username": "ivan_dev"}}}],
        }).encode())
        with patch("urllib.request.urlopen") as m_open:
            m_open.return_value.__enter__.return_value = fake_resp
            info = detect_chat_info("tok")
        self.assertEqual(info["chat_id"], "98765")
        self.assertIn("@ivan_dev", info["display_name"])


if __name__ == "__main__":
    unittest.main()
