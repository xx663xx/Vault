import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ymexport.archive import Snapshot
from ymexport.exporter import Exporter
from ymexport.pipeline import load_ledger, load_manual_sources, run_restore_pipeline
from ymexport.reports import render as render_report
from ymexport.restore import media_tool, probe
from ymexport.self_update import looks_like_extractor_breakage, maybe_update_ytdlp
from ymexport.sources import score_external_candidate, search_external_candidates
from ymexport.telegram_notify import (
    build_delta_message,
    notify_critical_error,
    notify_restore_changes,
    save_credentials,
    seed_state_from_ledger,
)

from tests.test_pipeline import FakeYandexWriteClient


def _make_state(track_id: str, memberships: dict, *, uid: str = "42") -> dict:
    collections = [{"id": "likes", "title": "Мне нравится", "owner_uid": uid}]
    for cid, m in memberships.items():
        if cid != "likes":
            collections.append({"id": cid, "title": m["title"], "owner_uid": cid.split(":", 1)[0]})
    return {
        "schema": 1,
        "account_uid": uid,
        "updated_at": "2026-12-26T00:00:00+00:00",
        "collections": collections,
        "tracks": {
            track_id: {
                "track_id": track_id,
                "status": "unavailable",
                "platform_loss": True,
                "first_platform_loss": "2026-12-20T00:00:00+00:00",
                "metadata": {
                    "title": "Test Track",
                    "artists": ["Test Artist"],
                    "album": "Test Album",
                    "duration_ms": 5000,
                },
                "memberships": {},
                "historical_memberships": dict(memberships),
            }
        },
        "events": [
            {
                "at": "2026-12-20T00:00:00+00:00",
                "track_id": track_id,
                "kind": "platform_unavailable",
                "from": "present",
                "to": "unavailable",
                "previous_memberships": dict(memberships),
                "memberships": {},
            }
        ],
    }


class UpgradingFakeClient(FakeYandexWriteClient):
    def __init__(self, uid="42"):
        super().__init__(uid=uid)
        self.unlike_calls = []

    def unlike_tracks(self, uid, track_refs):
        self.unlike_calls.append(list(track_refs))
        remove_ids = {ref.split(":", 1)[0] for ref in track_refs}
        self.likes = [x for x in self.likes if x["id"] not in remove_ids]
        return True


def _make_clean_audio(path: Path, cover_path: Path):
    """Create a 5s multi-harmonic fullband WAV + valid cover JPEG for fast tests."""
    subprocess.run(
        [
            media_tool("ffmpeg"), "-v", "error", "-y",
            "-f", "lavfi", "-i",
            "aevalsrc=0.15*sin(2*PI*220*t)+0.12*sin(2*PI*1200*t)+0.1*sin(2*PI*6500*t)+0.08*sin(2*PI*15200*t)"
            "|0.15*sin(2*PI*220*t+0.4)+0.12*sin(2*PI*1200*t+0.3)+0.1*sin(2*PI*6500*t+0.5)+0.08*sin(2*PI*15200*t+0.2):s=44100:d=5",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            media_tool("ffmpeg"), "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=navy:s=600x600:d=1",
            "-frames:v", "1", str(cover_path),
        ],
        check=True,
        capture_output=True,
    )


class FastMonitorApi:
    token = "secret"

    def __init__(self):
        self.calls = []
        self.revision = 5

    def request(self, path, data=None):
        return {"result": self.result(path, data)}

    def result(self, path, data=None):
        self.calls.append((path, dict(data) if data else None))
        if path == "/account/status":
            return {"account": {"uid": "42", "login": "user"}}
        if path == "/users/42/likes/tracks":
            return {"library": {"tracks": [
                {"id": "101", "albumId": "1"},
                {"id": "ugc-ok-1"},
            ]}}
        if path == "/users/42/playlists/list":
            return [{"owner": {"uid": "42"}, "kind": 10, "title": "ночной",
                     "revision": self.revision, "trackCount": 1, "modified": "2026-12-01T10:00:00Z"}]
        if path == "/users/42/likes/playlists":
            return []
        if path == "/users/42/playlists/10":
            return {
                "owner": {"uid": "42"}, "kind": 10, "title": "ночной",
                "revision": self.revision, "trackCount": 1, "modified": "2026-12-01T10:00:00Z",
                "tracks": [{"id": "101", "albumId": "1"}],
            }
        if path == "/tracks" and data:
            ids = [x for x in data["track-ids"].split(",") if x]
            out = []
            for tid in ids:
                if tid.split(":", 1)[0] == "101":
                    out.append({"id": "101", "title": "Song", "artists": [{"name": "Band"}],
                                "albums": [{"id": 1, "title": "Alb"}], "available": True, "durationMs": 180000})
            return out
        raise AssertionError(f"Unexpected path {path}")


class EnhancementsTests(unittest.TestCase):
    def test_fast_monitor_skips_unchanged_end_reread_and_known_ugc_batch(self):
        api = FastMonitorApi()
        known_tracks = {
            "ugc-ok-1": {
                "status": "present",
                "metadata": {
                    "title": "My Upload",
                    "artists": ["Me"],
                    "is_upload": True,
                    "upload_owner_uids": ["42"],
                    "filename": "my.mp3",
                    "duration_ms": 200000,
                },
            }
        }
        with TemporaryDirectory() as tmp:
            lib = Exporter(api, Snapshot(tmp, api.token), notify=lambda *_: None,
                           fast_monitor=True, known_tracks=known_tracks, read_workers=2).run()
        self.assertEqual(lib["issues"], [])
        pl_reads = [c for c in api.calls if c[0] == "/users/42/playlists/10"]
        self.assertEqual(len(pl_reads), 1, "Unchanged playlist body should not be re-read at :end")
        batch_calls = [c[1]["track-ids"] for c in api.calls if c[0] == "/tracks"]
        self.assertEqual(batch_calls, ["101:1"], "Known healthy personal UGC should be skipped from /tracks batch")
        ugc_rows = [r for r in lib["occurrences"] if r["track_id"] == "ugc-ok-1"]
        self.assertEqual(len(ugc_rows), 1)
        self.assertEqual(ugc_rows[0]["title"], "My Upload")
        self.assertTrue(ugc_rows[0]["is_upload"])

    def test_bandcamp_scoring_and_youtube_topic_search(self):
        source = {"title": "Deep Space", "artists": ["Analog Kids"], "duration_ms": 240000}
        bc = {
            "id": "bc1",
            "title": "Deep Space",
            "artist": "Analog Kids",
            "uploader": "Analog Kids",
            "duration": 240,
            "webpage_url": "https://analogkids.bandcamp.com/track/deep-space",
        }
        yt = {
            "id": "yt1",
            "title": "Analog Kids - Deep Space",
            "uploader": "Random Channel",
            "duration": 240,
            "webpage_url": "https://www.youtube.com/watch?v=yt1",
        }
        s_bc = score_external_candidate(source, bc, "bandcamp")
        s_yt = score_external_candidate(source, yt, "youtube")
        self.assertIsNotNone(s_bc)
        self.assertIsNotNone(s_yt)
        self.assertGreater(s_bc["score"], s_yt["score"])

        seen_targets = []
        def fake_extract(target, *args, **kwargs):
            seen_targets.append(target)
            return {"entries": []}

        with patch("ymexport.sources._ydl_extract_with_retry", side_effect=fake_extract), \
             patch("ymexport.sources.search_bandcamp_tracks", return_value=[bc]) as bc_mock:
            cands = search_external_candidates(source)
        self.assertTrue(any(" topic" in t and t.startswith("ytsearch4:") for t in seen_targets))
        bc_mock.assert_called_once()
        self.assertEqual(cands[0]["platform"], "bandcamp")

    def test_self_update_ytdlp_cooldown_and_error_detection(self):
        self.assertTrue(looks_like_extractor_breakage("ERROR: Signature solving failed: n challenge"))
        self.assertFalse(looks_like_extractor_breakage("HTTP Error 404: Not Found"))

        calls = []
        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with TemporaryDirectory() as tmp:
            st = Path(tmp) / "ytdlp-update.json"
            r1 = maybe_update_ytdlp(reason="scheduled", interval_days=30, state_path=st,
                                    runner=fake_run, notify=lambda *_: None)
            self.assertTrue(r1["updated"])
            self.assertEqual(len(calls), 1)
            r2 = maybe_update_ytdlp(reason="scheduled", interval_days=30, state_path=st,
                                    runner=fake_run, notify=lambda *_: None)
            self.assertTrue(r2["skipped"])
            self.assertEqual(len(calls), 1)
            # Even extractor_error respects 24h cooldown right after an attempt.
            r3 = maybe_update_ytdlp(reason="extractor_error", state_path=st,
                                    runner=fake_run, notify=lambda *_: None)
            self.assertTrue(r3["skipped"])

    def test_manual_sources_breaks_cooldown_and_restores_track(self):
        client = UpgradingFakeClient()
        client.playlists["42:10"] = {
            "title": "ночной",
            "revision": 1,
            "tracks": [{"id": "901", "albumId": "1"}],
        }
        client.probe_responses["901"] = [{"id": "901", "available": False, "error": "no-rights"}]
        state = _make_state("901", {
            "42:10": {"title": "ночной", "positions": [1]},
            "likes": {"title": "Мне нравится", "positions": [1]},
        })
        state["tracks"]["901"]["metadata"]["duration_ms"] = 5000

        with TemporaryDirectory() as tmp:
            lib = Path(tmp) / "lib"
            out = Path(tmp) / "out"
            lib.mkdir()
            wav = Path(tmp) / "manual.wav"
            cover = Path(tmp) / "cover.jpg"
            _make_clean_audio(wav, cover)

            # First run: nothing found -> enters 3-day cooldown.
            with patch("ymexport.pipeline.search_external_candidates", return_value=[]):
                r1 = run_restore_pipeline(state, lib, out, client, apply_writes=True,
                                          retry_not_found_days=3, notify=lambda *_: None)
            self.assertEqual(r1["counts"].get("source_not_found"), 1)

            # User adds manual link in manual-sources.json -> immediately breaks cooldown!
            (lib / "manual-sources.json").write_text(json.dumps({
                "_comment": "ignore me",
                "901": {"url": "https://artist.bandcamp.com/track/demo", "skip_quality_check": True},
            }), encoding="utf-8")
            parsed = load_manual_sources(lib)
            self.assertIn("901", parsed)
            self.assertNotIn("_comment", parsed)

            def fake_dl(cand, dl_dir, exp_ms, probe_fn):
                self.assertEqual(cand["match_mode"], "manual_url")
                return wav, {
                    **cand,
                    "webpage_url": cand["url"],
                    "thumbnail": "",
                    "actual_duration_s": 5.0,
                    "audio_info": probe(wav),
                }

            with patch("ymexport.pipeline.download_external_audio", side_effect=fake_dl), \
                 patch("ymexport.pipeline.resolve_artwork", return_value=(cover, "itunes")):
                r2 = run_restore_pipeline(state, lib, out, client, apply_writes=True,
                                          retry_not_found_days=3, cleanup_after_restore=False,
                                          notify=lambda *_: None)
            self.assertEqual(r2["counts"].get("restored"), 1)
            ledger = load_ledger(out, "42")
            self.assertEqual(ledger["tracks"]["901"]["source_origin"], "manual_url")
            self.assertEqual(client.upload_calls, 1)

    def test_ugc_upgraded_to_official_yandex_when_original_returns_and_gray_kept_for_alt_id(self):
        # Case A: Original track 902 returns to Yandex (status='present' in monitor state).
        client = UpgradingFakeClient()
        client.playlists["42:10"] = {
            "title": "ночной",
            "revision": 3,
            "tracks": [
                {"id": "ugc-old", "albumId": ""},
                {"id": "902", "albumId": "50"},
            ],
        }
        client.likes = [{"id": "ugc-old", "albumId": ""}, {"id": "902", "albumId": "50"}]
        client.tracks["902"] = {
            "id": "902",
            "title": "Test Track",
            "artists": [{"name": "Test Artist"}],
            "albums": [{"id": 50, "title": "Test Album"}],
            "available": True,
            "durationMs": 5000,
        }
        state = _make_state("902", {
            "42:10": {"title": "ночной", "positions": [1]},
            "likes": {"title": "Мне нравится", "positions": [1]},
        })
        state["tracks"]["902"]["status"] = "present"

        with TemporaryDirectory() as tmp:
            lib = Path(tmp) / "lib"
            out = Path(tmp) / "out"
            lib.mkdir()
            out.mkdir()
            (out / "restore-state.json").write_text(json.dumps({
                "schema": 1,
                "account_uid": "42",
                "updated_at": "2026-12-20T00:00:00+00:00",
                "tracks": {
                    "902": {
                        "source_track_id": "902",
                        "title": "Test Track",
                        "artist": "Test Artist",
                        "artists": ["Test Artist"],
                        "album": "Test Album",
                        "duration_ms": 5000,
                        "status": "restored",
                        "strategy": "ugc_upload",
                        "source_origin": "soundcloud",
                        "copy_track_id": "ugc-old",
                        "copy_album_id": "",
                        "playback_verified": True,
                        "destinations": {
                            "42:10": {"id": "42:10", "kind": "owned_playlist", "title": "ночной", "status": "done"},
                            "likes": {"id": "likes", "kind": "likes", "title": "Мне нравится", "status": "done"},
                        },
                    }
                },
                "test_runs": {},
            }), encoding="utf-8")

            report = run_restore_pipeline(state, lib, out, client, apply_writes=True, notify=lambda *_: None)
            self.assertEqual(report["upgraded"], ["902"])
            self.assertEqual([t["id"] for t in client.playlists["42:10"]["tracks"]], ["902"])
            self.assertEqual([t["id"] for t in client.likes], ["902"])
            self.assertEqual(client.unlike_calls, [["ugc-old"]])
            ledger = load_ledger(out, "42")
            self.assertEqual(ledger["tracks"]["902"]["strategy"], "yandex_catalog")
            self.assertEqual(ledger["tracks"]["902"]["copy_track_id"], "902")
            self.assertEqual(ledger["tracks"]["902"]["upgraded_from_ugc_id"], "ugc-old")

        # Case B: Official alternate Yandex ID 777 appears while original 903 stays gray -> gray row NOT deleted!
        client2 = UpgradingFakeClient()
        client2.playlists["42:10"] = {
            "title": "ночной",
            "revision": 2,
            "tracks": [
                {"id": "111", "albumId": "1"},
                {"id": "ugc-903", "albumId": ""},
                {"id": "903", "albumId": "1"},
            ],
        }
        client2.likes = [{"id": "ugc-903", "albumId": ""}]
        client2.probe_responses["903"] = [{"id": "903", "available": False, "error": "no-rights"}]
        official_alt = {
            "id": "777",
            "title": "Test Track",
            "artists": [{"name": "Test Artist"}],
            "albums": [{"id": 77, "title": "Test Album"}],
            "available": True,
            "durationMs": 5000,
        }
        client2.tracks["777"] = official_alt
        client2.search_results = [official_alt]
        state2 = _make_state("903", {
            "42:10": {"title": "ночной", "positions": [2]},
            "likes": {"title": "Мне нравится", "positions": [1]},
        })
        state2["tracks"]["903"]["metadata"]["duration_ms"] = 5000

        with TemporaryDirectory() as tmp:
            lib = Path(tmp) / "lib"
            out = Path(tmp) / "out"
            lib.mkdir()
            out.mkdir()
            (out / "restore-state.json").write_text(json.dumps({
                "schema": 1,
                "account_uid": "42",
                "updated_at": "2026-12-20T00:00:00+00:00",
                "tracks": {
                    "903": {
                        "source_track_id": "903",
                        "title": "Test Track",
                        "artist": "Test Artist",
                        "artists": ["Test Artist"],
                        "album": "Test Album",
                        "duration_ms": 5000,
                        "status": "restored",
                        "strategy": "ugc_upload",
                        "source_origin": "youtube",
                        "copy_track_id": "ugc-903",
                        "copy_album_id": "",
                        "playback_verified": True,
                        "destinations": {
                            "42:10": {"id": "42:10", "kind": "owned_playlist", "title": "ночной", "status": "done"},
                            "likes": {"id": "likes", "kind": "likes", "title": "Мне нравится", "status": "done"},
                        },
                    }
                },
                "test_runs": {},
            }), encoding="utf-8")

            report2 = run_restore_pipeline(state2, lib, out, client2, apply_writes=True, notify=lambda *_: None)
            self.assertEqual(report2["upgraded"], ["903"])
            # Gray original 903 MUST remain untouched; ugc-903 replaced in-place by official 777!
            self.assertEqual([t["id"] for t in client2.playlists["42:10"]["tracks"]], ["111", "777", "903"])
            self.assertEqual([t["id"] for t in client2.likes], ["777"])
            self.assertEqual(client2.unlike_calls, [["ugc-903"]])

    def test_telegram_zero_spam_delta_and_report_labels(self):
        ledger1 = {
            "tracks": {
                "1": {
                    "source_track_id": "1", "artist": "A", "title": "One",
                    "status": "restored", "strategy": "ugc_upload", "source_origin": "bandcamp",
                    "destinations": {"likes": {"kind": "likes", "status": "done"}},
                },
                "2": {
                    "source_track_id": "2", "artist": "B", "title": "Two",
                    "status": "source_not_found", "last_error": "Не найден",
                },
            }
        }
        with TemporaryDirectory() as tmp:
            creds = Path(tmp) / "tg.json"
            tg_state = Path(tmp) / "tg-state.json"
            save_credentials("fake-token", "12345", creds)
            seed_state_from_ledger(ledger1, tg_state)

            sent = []
            def fake_send(tok, cid, text):
                sent.append(text)
                return True

            cfg = {"telegram_enabled": True, "telegram_chat_id": "12345"}
            # Quiet day: exact same ledger -> ZERO messages!
            self.assertFalse(notify_restore_changes(ledger1, config=cfg, creds_path=creds, state_path=tg_state, sender=fake_send))
            self.assertEqual(sent, [])

            # Track 1 upgraded to official Yandex, track 3 newly restored, track 4 newly stuck.
            ledger2 = {
                "tracks": {
                    **ledger1["tracks"],
                    "1": {
                        **ledger1["tracks"]["1"],
                        "strategy": "yandex_catalog",
                        "upgraded_from_ugc_id": "ugc-1",
                    },
                    "3": {
                        "source_track_id": "3", "artist": "C", "title": "Three",
                        "status": "restored", "strategy": "ugc_upload", "source_origin": "manual_url",
                        "destinations": {"42:10": {"kind": "owned_playlist", "title": "ночной", "status": "done", "applied_position": 5}},
                    },
                    "4": {
                        "source_track_id": "4", "artist": "D", "title": "Four",
                        "status": "low_audio_quality", "audio_quality": {"quality_score": 31},
                    },
                }
            }
            self.assertTrue(notify_restore_changes(ledger2, config=cfg, creds_path=creds, state_path=tg_state, sender=fake_send))
            self.assertEqual(len(sent), 1)
            self.assertIn("Заменено на оригинал Яндекса (1)", sent[0])
            self.assertIn("Восстановлено (1)", sent[0])
            self.assertIn("ночной #5", sent[0])
            self.assertIn("Не удалось восстановить (1)", sent[0])
            self.assertIn("31/100", sent[0])

            # Next day with no new changes -> silent again (never repeats track 2 or track 4)!
            self.assertFalse(notify_restore_changes(ledger2, config=cfg, creds_path=creds, state_path=tg_state, sender=fake_send))
            self.assertEqual(len(sent), 1)

            # Critical alert obeys 24h cooldown.
            self.assertTrue(notify_critical_error("token_expired", "Токен истек", config=cfg, creds_path=creds, state_path=tg_state, sender=fake_send))
            self.assertFalse(notify_critical_error("token_expired", "Токен истек", config=cfg, creds_path=creds, state_path=tg_state, sender=fake_send))
            self.assertEqual(len(sent), 2)

        # HTML report shows Bandcamp, manual_url, and upgraded-to-Yandex labels.
        state = _make_state("1", {"likes": {"title": "Мне нравится", "positions": [1]}})
        html_out = render_report(state, problems=True, restore_ledger={
            "tracks": {
                "1": {
                    "status": "restored",
                    "source_origin": "bandcamp",
                    "copy_track_id": "777",
                    "upgraded_from_ugc_id": "ugc-old",
                    "destinations": {"likes": {"kind": "likes", "title": "Мне нравится", "status": "done"}},
                }
            }
        })
        self.assertIn("Bandcamp", html_out)
        self.assertIn("Заменен на оригинал Яндекса (была UGC ugc-old)", html_out)


if __name__ == "__main__":
    unittest.main()
