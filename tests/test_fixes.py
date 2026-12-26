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
