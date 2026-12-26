import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from ymexport.artwork import _validate_public_https_url
from ymexport.audio_quality import SAMPLE_RATE, analyze_audio_quality
from ymexport.reports import render as render_report
from ymexport.restore import media_tool, probe
from ymexport.sources import _interleave_by_platform, select_best_external_audio


def _write_wav(path: Path, stereo: np.ndarray) -> None:
    import wave

    clipped = np.clip(stereo, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm16.tobytes())


def _rich_music_like_signal(duration_s: float = 5.0, seed: int = 7) -> np.ndarray:
    """Generate a broadband stereo signal with harmonic midband + natural HF energy up to ~20.5 kHz."""
    rng = np.random.default_rng(seed)
    n = int(SAMPLE_RATE * duration_s)
    t = np.arange(n, dtype=np.float32) / SAMPLE_RATE
    # Midband chords + distinct L/R stereo shimmer + broadband pink-like noise up to 20.5 kHz.
    mid = (
        0.22 * np.sin(2 * np.pi * 440.0 * t)
        + 0.18 * np.sin(2 * np.pi * 880.0 * t)
        + 0.14 * np.sin(2 * np.pi * 1760.0 * t)
    )
    white_l = rng.standard_normal(n).astype(np.float32)
    white_r = rng.standard_normal(n).astype(np.float32)
    left = mid + 0.12 * white_l + 0.08 * np.sin(2 * np.pi * 19200.0 * t)
    right = mid + 0.12 * white_r + 0.08 * np.sin(2 * np.pi * 19500.0 * t + 0.7)
    stereo = np.stack([left, right], axis=1)
    peak = float(np.max(np.abs(stereo))) or 1.0
    return (0.75 * stereo / peak).astype(np.float32)


class AudioQualityTests(unittest.TestCase):
    def setUp(self):
        try:
            self.ffmpeg = media_tool("ffmpeg")
            media_tool("ffprobe")
        except OSError as exc:
            self.skipTest(str(exc))

    def test_distinguishes_clean_fullband_from_fake_320k_and_clipping_and_mono(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            wav = root / "master.wav"
            _write_wav(wav, _rich_music_like_signal(5.0))

            clean_mp3 = root / "clean_320.mp3"
            low64 = root / "low64.mp3"
            fake320 = root / "fake320.mp3"
            mono_mp3 = root / "mono_320.mp3"
            clipped_mp3 = root / "clipped_320.mp3"

            subprocess.run([self.ffmpeg, "-v", "error", "-i", str(wav), "-b:a", "320k", str(clean_mp3)], check=True)
            subprocess.run([self.ffmpeg, "-v", "error", "-i", str(wav), "-b:a", "64k", str(low64)], check=True)
            subprocess.run([self.ffmpeg, "-v", "error", "-i", str(low64), "-b:a", "320k", str(fake320)], check=True)
            subprocess.run([self.ffmpeg, "-v", "error", "-i", str(wav), "-ac", "1", "-b:a", "320k", str(mono_mp3)], check=True)
            subprocess.run([self.ffmpeg, "-v", "error", "-i", str(wav), "-af", "volume=18dB", "-b:a", "320k", str(clipped_mp3)], check=True)

            q_clean = analyze_audio_quality(clean_mp3)
            q_fake = analyze_audio_quality(fake320)
            q_mono = analyze_audio_quality(mono_mp3)
            q_clip = analyze_audio_quality(clipped_mp3)

            self.assertTrue(q_clean["acceptable"], q_clean)
            self.assertGreaterEqual(q_clean["cutoff_hz"], 18500)
            self.assertEqual(q_clean["stereo_mode"], "stereo")

            # Fake 320k transcoded from 64k must be caught despite container saying 320 kbps!
            self.assertEqual(q_fake["native_bitrate_kbps"], 320)
            self.assertFalse(q_fake["acceptable"], q_fake)
            self.assertLess(q_fake["cutoff_hz"], 12800)
            self.assertGreater(q_clean["quality_score"], q_fake["quality_score"] + 30.0)

            self.assertEqual(q_mono["stereo_mode"], "mono")
            self.assertGreater(q_clean["quality_score"], q_mono["quality_score"])

            self.assertFalse(q_clip["acceptable"], q_clip)
            self.assertGreater(q_clip["clipping_ratio"], 0.015)

    def test_select_best_external_audio_prefers_cleaner_second_candidate(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            wav = root / "master.wav"
            _write_wav(wav, _rich_music_like_signal(4.0))

            low96 = root / "low96.mp3"
            mediocre = root / "mediocre.mp3"
            clean = root / "clean.mp3"
            subprocess.run([self.ffmpeg, "-v", "error", "-i", str(wav), "-b:a", "96k", str(low96)], check=True)
            subprocess.run([self.ffmpeg, "-v", "error", "-i", str(low96), "-b:a", "320k", str(mediocre)], check=True)
            subprocess.run([self.ffmpeg, "-v", "error", "-i", str(wav), "-b:a", "320k", str(clean)], check=True)

            candidates = [
                {"platform": "soundcloud", "url": "https://sc/bad", "score": 1.0},
                {"platform": "youtube", "url": "https://yt/clean", "score": 0.98},
            ]

            def fake_download(cand, dl_dir, expected_ms, probe_fn):
                dl_dir.mkdir(parents=True, exist_ok=True)
                target = dl_dir / "source.mp3"
                src = mediocre if cand["platform"] == "soundcloud" else clean
                target.write_bytes(src.read_bytes())
                info = probe_fn(target)
                return target, {**cand, "webpage_url": cand["url"], "actual_duration_s": 4.0, "audio_info": info}

            with patch("ymexport.sources.download_external_audio", side_effect=fake_download):
                winner, meta, compared, err = select_best_external_audio(
                    candidates, root / "dl", 4000, probe, notify=lambda _: None,
                )

            self.assertIsNotNone(winner)
            self.assertEqual(err, "")
            self.assertEqual(meta["platform"], "youtube")
            self.assertEqual(len(compared), 2)
            self.assertEqual(meta["audio_quality"]["candidates_compared"], 2)
            # Losing candidate directory must be cleaned up.
            self.assertFalse((root / "dl" / "cand_0").exists())
            self.assertTrue(winner.is_file())

    def test_select_best_external_audio_rejects_when_all_candidates_are_garbage(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            wav = root / "master.wav"
            _write_wav(wav, _rich_music_like_signal(4.0))
            garbage = root / "garbage.mp3"
            subprocess.run([self.ffmpeg, "-v", "error", "-i", str(wav), "-b:a", "64k", str(garbage)], check=True)

            candidates = [{"platform": "soundcloud", "url": "https://sc/garbage", "score": 1.0}]

            def fake_download(cand, dl_dir, expected_ms, probe_fn):
                dl_dir.mkdir(parents=True, exist_ok=True)
                target = dl_dir / "source.mp3"
                target.write_bytes(garbage.read_bytes())
                return target, {**cand, "webpage_url": cand["url"], "actual_duration_s": 4.0, "audio_info": probe_fn(target)}

            with patch("ymexport.sources.download_external_audio", side_effect=fake_download):
                winner, meta, compared, err = select_best_external_audio(
                    candidates, root / "dl", 4000, probe, notify=lambda _: None,
                )

            self.assertIsNone(winner)
            self.assertFalse(meta["audio_quality"]["acceptable"])
            self.assertTrue(err)

    def test_muffled_lofi_track_accepted_alone_but_loses_to_brighter_clean_copy(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            wav = root / "master.wav"
            _write_wav(wav, _rich_music_like_signal(5.0))

            # Gentle analog-style low-pass rolloff (like lo-fi / "outside the club" sound), clean 320k.
            muffled = root / "muffled_320.mp3"
            bright = root / "bright_320.mp3"
            subprocess.run(
                [self.ffmpeg, "-v", "error", "-i", str(wav),
                 "-af", "lowpass=f=1800:poles=2,lowpass=f=3200:poles=2",
                 "-b:a", "320k", str(muffled)],
                check=True,
            )
            subprocess.run([self.ffmpeg, "-v", "error", "-i", str(wav), "-b:a", "320k", str(bright)], check=True)

            q_muffled = analyze_audio_quality(muffled)
            self.assertLess(q_muffled["cutoff_hz"], 12800, q_muffled)
            self.assertIsNone(q_muffled["brickwall_hz"], q_muffled)
            self.assertTrue(q_muffled["dark_spectrum"], q_muffled)
            self.assertTrue(q_muffled["acceptable"], q_muffled)

            # Alone: muffled clean track is accepted instead of rejected!
            def fake_dl_muffled(cand, dl_dir, expected_ms, probe_fn):
                dl_dir.mkdir(parents=True, exist_ok=True)
                target = dl_dir / "source.mp3"
                src = muffled if "muffled" in cand["url"] else bright
                target.write_bytes(src.read_bytes())
                return target, {**cand, "webpage_url": cand["url"], "actual_duration_s": 5.0, "audio_info": probe_fn(target)}

            with patch("ymexport.sources.download_external_audio", side_effect=fake_dl_muffled):
                w1, m1, _, e1 = select_best_external_audio(
                    [{"platform": "youtube", "url": "https://yt/muffled", "score": 1.0}],
                    root / "dl1", 5000, probe, notify=lambda _: None,
                )
            self.assertIsNotNone(w1, e1)
            self.assertTrue(m1["audio_quality"]["acceptable"])
            self.assertEqual(m1["audio_quality"]["native_bitrate_kbps"], 320)

            # Against a brighter clean copy: brighter copy still wins!
            with patch("ymexport.sources.download_external_audio", side_effect=fake_dl_muffled):
                w2, m2, _, e2 = select_best_external_audio(
                    [
                        {"platform": "soundcloud", "url": "https://sc/muffled", "score": 1.0},
                        {"platform": "youtube", "url": "https://yt/bright", "score": 0.99},
                    ],
                    root / "dl2", 5000, probe, notify=lambda _: None,
                )
            self.assertIsNotNone(w2, e2)
            self.assertEqual(m2["url"], "https://yt/bright")

    def test_report_renders_quality_metrics_and_low_quality_status(self):
        state = {
            "updated_at": "2026-12-26T00:00:00+00:00",
            "collections": [],
            "tracks": {
                "1": {
                    "status": "unavailable",
                    "platform_loss": True,
                    "first_platform_loss": "2026-12-25T10:00:00+00:00",
                    "memberships": {},
                    "historical_memberships": {"likes": {"title": "Мне нравится", "positions": [1]}},
                    "metadata": {"title": "Song", "artists": ["Artist"], "album": "Alb"},
                }
            },
            "events": [],
        }
        ledger = {
            "tracks": {
                "1": {
                    "status": "low_audio_quality",
                    "audio_quality": {
                        "quality_score": 21.5,
                        "cutoff_hz": 10600,
                        "artifact_index": 0.61,
                        "stereo_mode": "stereo",
                        "candidates_compared": 2,
                    },
                    "destinations": {"likes": {"id": "likes", "kind": "likes", "title": "Мне нравится", "status": "pending"}},
                    "last_error": "сильно срезаны высокие частоты",
                }
            }
        }
        page = render_report(state, True, restore_ledger=ledger)
        self.assertIn("В очереди (низкое качество звука)", page)
        self.assertIn("21.5/100", page)
        self.assertIn("10.6 кГц", page)
        self.assertIn("вариантов: 2", page)

    def test_platform_interleaving_and_artwork_ssrf_guard(self):
        cands = [
            {"platform": "soundcloud", "url": "sc1", "score": 1.05},
            {"platform": "soundcloud", "url": "sc2", "score": 1.04},
            {"platform": "soundcloud", "url": "sc3", "score": 1.03},
            {"platform": "youtube", "url": "yt1", "score": 0.99},
            {"platform": "youtube", "url": "yt2", "score": 0.98},
        ]
        ordered = _interleave_by_platform(cands)
        self.assertEqual([c["url"] for c in ordered], ["sc1", "yt1", "sc2", "yt2", "sc3"])

        self.assertEqual(_validate_public_https_url("https://is1-ssl.mzstatic.com/img.jpg"),
                         "https://is1-ssl.mzstatic.com/img.jpg")
        for bad in ("http://example.com/a.jpg", "https://localhost/a.jpg", "https://127.0.0.1/a.jpg",
                    "https://192.168.1.1/a.jpg", "https://user:pass@example.com/a.jpg"):
            with self.assertRaises(ValueError):
                _validate_public_https_url(bad)


if __name__ == "__main__":
    unittest.main()
