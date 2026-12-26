import json
import subprocess
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from ymexport.archive import MemorySnapshot
from ymexport.artwork import resolve_artwork
from ymexport.exporter import Exporter
from ymexport.os_scheduler import (
    convert_schedule_to_local_time,
    render_systemd_bot_unit,
    render_systemd_monitor_units,
)
from ymexport.pipeline import (
    _cleanup_track_artifacts,
    _dir_signature,
    _ensure_ugc_uploaded,
    build_dry_run_summary,
    cleanup_orphaned_artifacts,
    list_deleted_playlists,
    load_ledger,
    load_manual_sources,
    mutate_ledger_track,
    restore_deleted_playlist,
    run_restore_pipeline,
    save_ledger,
)
from ymexport.restore import media_tool, probe_cached
from ymexport.self_update import looks_like_extractor_breakage, maybe_update_ytdlp
from ymexport.storage import read_json_cached
from ymexport.transport import ApiError, dump_json

from tests.test_enhancements import FastMonitorApi
from tests.test_pipeline import FakeYandexWriteClient


class ImprovementsTests(unittest.TestCase):
    def test_concurrent_ignore_survives_pipeline_save_ledger(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            ledger = {
                "schema": 1,
                "account_uid": "42",
                "tracks": {"100": {"source_track_id": "100", "status": "pending", "title": "Song"}},
                "test_runs": {},
            }
            save_ledger(out, ledger)

            # Bot marks track 100 as ignored on disk while pipeline still holds old in-memory dict.
            mutate_ledger_track(
                out,
                "42",
                "100",
                lambda tracks, tid: tracks[tid].update(status="ignored", ignored_at="2026-12-26T20:00:00+00:00"),
            )
            # Pipeline writes its stale in-memory ledger -> disk 'ignored' MUST be preserved!
            ledger["tracks"]["100"]["last_error"] = "something"
            save_ledger(out, ledger)
            reloaded = load_ledger(out, "42")
            self.assertEqual(reloaded["tracks"]["100"]["status"], "ignored")

    def test_dir_signature_ignores_manual_sources_and_dotfiles_and_cleanup_removes_consumed_manual(self):
        with TemporaryDirectory() as tmp:
            lib = Path(tmp) / "manual"
            out = Path(tmp) / "queue"
            lib.mkdir()
            out.mkdir()
            sig_empty = _dir_signature(lib)
            (lib / "manual-sources.json").write_text(json.dumps({"100": "https://youtu.be/abc"}), encoding="utf-8")
            (lib / ".DS_Store").write_bytes(b"junk")
            (lib / "telegram_100.mp3").write_bytes(b"audio")
            self.assertEqual(_dir_signature(lib), sig_empty)

            # Cleanup after restore deletes telegram_100.mp3 and removes track 100 from manual-sources.json!
            entry = {"source_track_id": "100", "status": "restored", "prepared_file": "", "preview_file": "", "preview_source_file": ""}
            _cleanup_track_artifacts(out, entry, library_dir=lib)
            self.assertFalse((lib / "telegram_100.mp3").exists())
            self.assertNotIn("100", load_manual_sources(lib))

            # Orphaned covers and dangling manual-sources entries are cleaned up.
            covers = out / "covers"
            covers.mkdir()
            stale_cover = covers / "old.jpg"
            stale_cover.write_bytes(b"\xff\xd8\xff")
            (lib / "manual-sources.json").write_text(json.dumps({"999": {"file": str(lib / "missing.mp3")}}), encoding="utf-8")
            removed = cleanup_orphaned_artifacts(out, lib, {"tracks": {}})
            self.assertEqual(removed["covers"], 1)
            self.assertEqual(removed["manual_entries"], 1)
            self.assertFalse(stale_cover.exists())

    def test_per_track_manual_source_breaks_cooldown_only_for_that_track(self):
        client = FakeYandexWriteClient()
        client.probe_responses["101"] = [{"id": "101", "available": False, "error": "no-rights"}]
        client.probe_responses["102"] = [{"id": "102", "available": False, "error": "no-rights"}]
        state = {
            "updated_at": "2026-12-26T00:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {
                "101": {"status": "unavailable", "metadata": {"title": "One", "artists": ["A"], "duration_ms": 5000}},
                "102": {"status": "unavailable", "metadata": {"title": "Two", "artists": ["B"], "duration_ms": 5000}},
            },
            "events": [
                {"track_id": "101", "kind": "platform_unavailable", "at": "2026-12-26T00:00:00+00:00",
                 "previous_memberships": {"likes": {"title": "Мне нравится", "positions": [1]}}},
                {"track_id": "102", "kind": "platform_unavailable", "at": "2026-12-26T00:00:00+00:00",
                 "previous_memberships": {"likes": {"title": "Мне нравится", "positions": [2]}}},
            ],
        }
        searched = []
        with TemporaryDirectory() as tmp:
            lib, out = Path(tmp) / "lib", Path(tmp) / "out"
            lib.mkdir()
            with patch("ymexport.pipeline.search_external_candidates", side_effect=lambda src, **kw: searched.append(src["track_id"]) or []):
                run_restore_pipeline(state, lib, out, client, apply_writes=False, retry_not_found_days=3, notify=lambda *_: None)
            self.assertEqual(searched, ["101", "102"])

            # Add manual source ONLY for 101 -> 102 must remain in cooldown!
            searched.clear()
            (lib / "manual-sources.json").write_text(json.dumps({"101": "https://example.com/t101"}), encoding="utf-8")
            with patch("ymexport.pipeline.download_external_audio", side_effect=ValueError("bad")), \
                 patch("ymexport.pipeline.search_external_candidates", side_effect=lambda src, **kw: searched.append(src["track_id"]) or []):
                run_restore_pipeline(state, lib, out, client, apply_writes=False, retry_not_found_days=3, notify=lambda *_: None)
            self.assertEqual(searched, [])

    def test_ugc_upload_retry_uses_single_attempt_and_cleans_orphan_stub(self):
        class StubCleanupClient(FakeYandexWriteClient):
            def __init__(self):
                super().__init__()
                self.attempts_seen = []
                self.deleted_stubs = []

            def ugc_upload_file(self, post_target, file_path, filename=None, *, attempts=3):
                self.attempts_seen.append(attempts)
                if len(self.attempts_seen) == 1:
                    self.playlists["42:10"]["tracks"].append({"id": "ugc-1", "albumId": ""})
                    raise ApiError("drop", 502)
                return super().ugc_upload_file(post_target, file_path, filename=filename)

            def change_playlist(self, uid, kind, revision, diff):
                for op in diff:
                    if op.get("op") == "delete":
                        self.deleted_stubs.append(self.playlists[f"{uid}:{kind}"]["tracks"][op["from"]]["id"])
                return super().change_playlist(uid, kind, revision, diff)

        client = StubCleanupClient()
        client.playlists["42:10"] = {"title": "p", "revision": 1, "tracks": []}
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            mp3 = out / "100.mp3"
            mp3.write_bytes(b"ID3mp3")
            entry = {"source_track_id": "100", "artist": "A", "title": "T", "prepared_file": str(mp3)}
            ledger = {"schema": 1, "account_uid": "42", "tracks": {"100": entry}, "test_runs": {}}
            copy_id = _ensure_ugc_uploaded(client, "42", entry, "10", ledger, out, notify=lambda *_: None)
            self.assertEqual(copy_id, "ugc-2")
            self.assertEqual(client.attempts_seen, [1, 1])
            self.assertEqual(client.deleted_stubs, ["ugc-1"])

    def test_resolve_artwork_is_lazy_and_skips_album_search_when_state_has_cover(self):
        client = MagicMock()
        state = {"tracks": {"1": {"metadata": {"album": "My Album", "artists": ["Band"], "album_cover_uri": "avatars.yandex.net/get-music-content/1/c/%%"}}}}
        with TemporaryDirectory() as tmp:
            covers = Path(tmp) / "covers"
            dummy = covers / "c.jpg"
            saved = lambda uri, d: (d.mkdir(parents=True, exist_ok=True), dummy.write_bytes(b"jpg"), dummy)[2]
            path, source = resolve_artwork(
                {"title": "Song", "artists": ["Band"], "album": "My Album"},
                covers,
                state=state,
                client=client,
                save_yandex_cover=saved,
                allow_external=False,
            )
            self.assertEqual(source, "yandex_state_album")
            self.assertEqual(path, dummy)
            client.search_albums.assert_not_called()

    def test_memory_snapshot_and_playlist_revision_cache_skip_refetch(self):
        api = FastMonitorApi()
        known_collections = [{
            "id": "42:10",
            "title": "ночной",
            "revision": 5,
            "declared_count": 1,
            "cached_refs": [["101", "1"]],
        }]
        known_tracks = {
            "ugc-ok-1": {
                "status": "present",
                "metadata": {"title": "My Upload", "artists": ["Me"], "is_upload": True, "upload_owner_uids": ["42"], "filename": "my.mp3"},
            }
        }
        lib = Exporter(
            api,
            MemorySnapshot(api.token),
            notify=lambda *_: None,
            fast_monitor=True,
            known_tracks=known_tracks,
            known_collections=known_collections,
            read_workers=2,
        ).run()
        self.assertEqual(lib["issues"], [])
        pl_reads = [c for c in api.calls if c[0] == "/users/42/playlists/10"]
        self.assertEqual(pl_reads, [], "Unchanged playlist revision must skip full playlist GET")
        self.assertEqual(len(lib["occurrences"]), 3)

    def test_self_update_tight_markers_and_no_deps(self):
        self.assertFalse(looks_like_extractor_breakage("ERROR: Requested format is not available"))
        self.assertTrue(looks_like_extractor_breakage("ERROR: n challenge solving failed"))
        cmds = []
        with TemporaryDirectory() as tmp:
            res = maybe_update_ytdlp(
                state_path=Path(tmp) / "u.json",
                runner=lambda cmd, **kw: cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
                notify=lambda *_: None,
            )
            self.assertTrue(res["updated"])
            self.assertIn("--no-deps", cmds[0])

    def test_os_scheduler_tz_conversion_and_linux_systemd_units(self):
        # 18:00 Europe/Moscow (+3) == 23:00 Asia/Irkutsk (+8)
        ref = datetime(2026, 12, 26, 12, 0, tzinfo=ZoneInfo("UTC"))
        h, m = convert_schedule_to_local_time(18, 30, "Europe/Moscow", reference_now=ref, system_tz=ZoneInfo("Asia/Irkutsk"))
        self.assertEqual((h, m), (23, 30))

        units = render_systemd_monitor_units(Path("/opt/vault"), 18, 0, "")
        self.assertIn("ymvault-monitor.service", units)
        self.assertIn("ymvault-monitor.timer", units)
        self.assertIn("Persistent=true", units["ymvault-monitor.timer"])
        bot_unit = render_systemd_bot_unit(Path("/opt/vault"))
        self.assertIn("Restart=on-failure", bot_unit)

    def test_dry_run_summary_and_restore_deleted_playlist(self):
        client = FakeYandexWriteClient()
        state = {
            "account_uid": "42",
            "updated_at": "2026-12-26T10:00:00+00:00",
            "collections": [{"id": "42:10", "title": "Ночной", "owner_uid": "42", "visibility": "private"}],
            "tracks": {
                "10": {"status": "present", "memberships": {"42:10": {"title": "Ночной", "positions": [1]}}, "metadata": {"title": "First", "artists": ["A"]}},
                "20": {"status": "unavailable", "historical_memberships": {"42:10": {"title": "Ночной", "positions": [2]}}, "metadata": {"title": "Second", "artists": ["B"]}},
            },
            "events": [{
                "track_id": "20", "kind": "platform_unavailable", "at": "2026-12-25T10:00:00+00:00",
                "previous_memberships": {"42:10": {"title": "Ночной", "positions": [2]}},
            }],
        }
        ledger = {
            "schema": 1,
            "account_uid": "42",
            "tracks": {
                "20": {
                    "source_track_id": "20",
                    "copy_track_id": "ugc-20",
                    "copy_album_id": "",
                    "status": "partial",
                    "destinations": {
                        "42:10": {"id": "42:10", "kind": "owned_playlist", "title": "Ночной", "status": "playlist_deleted"},
                    },
                }
            },
            "test_runs": {},
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = build_dry_run_summary(state, root / "lib", root / "out", ledger={"tracks": {}})
            self.assertEqual(plan["track_count"], 1)
            self.assertEqual(plan["playlist_count"], 1)

            deleted = list_deleted_playlists(state, ledger)
            self.assertEqual(len(deleted), 1)
            self.assertEqual(deleted[0]["track_count"], 2)

            res = restore_deleted_playlist(client, state, ledger, root / "out", "42:10", notify=lambda *_: None)
            self.assertEqual(res["tracks_added"], 2)
            new_pl = client.playlists[res["new_playlist_id"]]
            self.assertEqual([t["id"] for t in new_pl["tracks"]], ["10", "ugc-20"])
            self.assertEqual(list_deleted_playlists(state, ledger), [])

    def test_probe_cached_and_compact_json_cache(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "state.json"
            dump_json(p, {"a": 1, "b": [1, 2, 3]}, compact=True)
            self.assertNotIn("\n", p.read_text(encoding="utf-8"))
            d1 = read_json_cached(p)
            d2 = read_json_cached(p)
            self.assertIs(d1, d2)

            f = Path(tmp) / "sample.mp3"
            f.write_bytes(b"dummy")
            with patch("ymexport.restore.probe", return_value={"format": {"duration": "3.0"}}) as m_probe:
                self.assertEqual(probe_cached(f), {"format": {"duration": "3.0"}})
                self.assertEqual(probe_cached(f), {"format": {"duration": "3.0"}})
                self.assertEqual(m_probe.call_count, 1)

    def test_missing_duration_tracks_match_external_and_reject_short_preview_and_wrong_collab(self):
        from ymexport.sources import score_external_candidate, score_yandex_candidate

        src = {"track_id": "72620160", "title": "You", "artists": ["Private Caller"], "duration_ms": None}
        full_sc = {
            "id": "sc1", "title": "You", "uploader": "Private Caller",
            "duration": 285.7, "webpage_url": "https://soundcloud.com/privatecaller-music/you",
        }
        preview_sc = {
            "id": "sc2", "title": "Private Caller - You", "uploader": "HOOVERSOUND",
            "duration": 61.5, "webpage_url": "https://soundcloud.com/hooversound/preview",
        }
        s_full = score_external_candidate(src, full_sc, "soundcloud")
        s_prev = score_external_candidate(src, preview_sc, "soundcloud")
        self.assertIsNotNone(s_full)
        self.assertEqual(s_full["match_mode"], "no_duration")
        if s_prev is not None:
            self.assertGreater(s_full["score"], s_prev["score"])

        # Without duration, solo artist 'Вирус' must NOT match collab ['DK', 'Вирус'] in Yandex catalog.
        solo_src = {"track_id": "2304717", "title": "Ты меня не ищи", "artists": ["Вирус"], "duration_ms": None}
        collab_cand = {
            "id": "103141476", "available": True, "title": "Ты меня не ищи",
            "artists": [{"name": "DK"}, {"name": "Вирус"}], "durationMs": 154600,
        }
        solo_cand = {
            "id": "999999", "available": True, "title": "Ты меня не ищи",
            "artists": [{"name": "Вирус"}], "durationMs": 292000,
        }
        self.assertIsNone(score_yandex_candidate(solo_src, collab_cand))
        self.assertIsNotNone(score_yandex_candidate(solo_src, solo_cand))

        # Trailing .mp3 and 'prod. by ... (Remix)' on SoundCloud still match the exact remix!
        remix_src = {
            "track_id": "134576109",
            "title": "Он мой plug (Tamik & Ghettoflex Remix)",
            "artists": ["ICEGERGERT", "TAMIK", "GHETTOFLEX"],
            "duration_ms": None,
        }
        sc_remix = {
            "id": "sc-r1",
            "title": "ICEGERGERT - Он мой plug prod. by TAMIK , GHETTOFLEX (Remix).mp3",
            "uploader": "Nikita",
            "duration": 263.4,
            "webpage_url": "https://soundcloud.com/nikita/plug-remix",
        }
        s_remix = score_external_candidate(remix_src, sc_remix, "soundcloud")
        self.assertIsNotNone(s_remix)
        self.assertEqual(s_remix["match_mode"], "no_duration")

    def test_queue_retry_processes_previously_unavailable_tracks_already_in_ledger_and_emits_progress(self):
        client = FakeYandexWriteClient()
        client.probe_responses["777"] = [{"id": "777", "available": False, "error": "no-rights"}]
        client.tracks["888"] = {"id": "888", "available": True, "title": "Song", "artists": [{"name": "Band"}]}
        client.search_results = [{
            "id": "888", "available": True, "title": "Song",
            "artists": [{"name": "Band"}], "albums": [{"id": 12, "title": "Alb"}], "durationMs": 180000,
        }]
        state = {
            "updated_at": "2026-12-26T10:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {
                "777": {
                    "status": "unavailable",
                    "memberships": {"likes": {"title": "Мне нравится", "positions": [1]}},
                    "metadata": {"title": "Song", "artists": ["Band"], "album": "", "duration_ms": None},
                }
            },
            "events": [],
        }
        progress_events = []
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out"
            out.mkdir()
            # Pre-existing gray track already sits in ledger with status=metadata_incomplete (like user's 10 stuck tracks).
            save_ledger(out, {
                "schema": 1,
                "account_uid": "42",
                "tracks": {"777": {"source_track_id": "777", "title": "Song", "artist": "Band", "status": "metadata_incomplete"}},
                "test_runs": {},
            })
            report = run_restore_pipeline(
                state,
                root / "lib",
                out,
                client,
                apply_writes=True,
                allow_external=False,
                notify=lambda *_: None,
                progress_cb=progress_events.append,
            )
            self.assertEqual(report["counts"], {"restored": 1})
            self.assertEqual(report["session_restored"], ["Band – Song"])
            self.assertTrue(any(ev.get("index") == 1 and ev.get("total") == 1 for ev in progress_events))

    def test_manual_cover_file_restores_missing_cover_track_and_cleans_up(self):
        try:
            ffmpeg = media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

        from PIL import Image

        client = FakeYandexWriteClient()
        client.probe_responses["515"] = [{"id": "515", "available": False, "error": "no-rights"}]
        state = {
            "updated_at": "2026-12-26T10:00:00+00:00",
            "account_uid": "42",
            "collections": [{"id": "likes", "title": "Мне нравится"}],
            "tracks": {
                "515": {
                    "status": "unavailable",
                    "memberships": {"likes": {"title": "Мне нравится", "positions": [1]}},
                    "metadata": {"title": "THE TRUTH", "artists": ["BERRYMANE"], "album": "", "duration_ms": 5000},
                }
            },
            "events": [{
                "track_id": "515", "kind": "platform_unavailable", "at": "2026-12-26T10:00:00+00:00",
                "previous_memberships": {"likes": {"title": "Мне нравится", "positions": [1]}},
            }],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "lib"
            out = root / "out"
            lib.mkdir()
            wav = root / "src.wav"
            subprocess.run(
                [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=5", str(wav)],
                check=True,
            )
            tg_cover = lib / "telegram_cover_515.jpg"
            Image.new("RGB", (600, 600), (180, 40, 40)).save(tg_cover, format="JPEG")
            (lib / "manual-sources.json").write_text(json.dumps({
                "515": {"file": str(wav), "cover_file": str(tg_cover), "skip_quality_check": True},
            }), encoding="utf-8")
            with patch("ymexport.pipeline.resolve_artwork", side_effect=AssertionError("Must use manual cover_file")):
                report = run_restore_pipeline(
                    state, lib, out, client,
                    apply_writes=True, allow_external=False, cleanup_after_restore=True, notify=lambda *_: None,
                )
            self.assertEqual(report["counts"], {"restored": 1})
            self.assertEqual(load_ledger(out, "42")["tracks"]["515"]["cover_source"], "manual_cover_file")
            self.assertFalse(tg_cover.exists())
            self.assertNotIn("515", load_manual_sources(lib))


if __name__ == "__main__":
    unittest.main()
