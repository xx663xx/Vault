"""Objective DSP spectral audio quality analyzer (cutoff, MDCT artifacts, stereo, clipping)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
from scipy.signal import stft

from .platform_utils import hidden_subprocess_kwargs

SAMPLE_RATE = 44100


def _decode_pcm_segment(ffmpeg: str, path: Path, start_s: float, duration_s: float) -> np.ndarray:
    cmd = [
        ffmpeg, "-v", "error", "-nostdin",
        "-ss", f"{max(0.0, start_s):.3f}",
        "-t", f"{duration_s:.3f}",
        "-i", str(path),
        "-vn", "-ac", "2", "-ar", str(SAMPLE_RATE),
        "-f", "f32le", "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=True, timeout=45, **hidden_subprocess_kwargs())
    raw = proc.stdout
    usable = (len(raw) // 8) * 8
    if usable == 0:
        return np.zeros((0, 2), dtype=np.float32)
    return np.frombuffer(raw[:usable], dtype=np.float32).reshape(-1, 2)


def _sample_audio(ffmpeg: str, path: Path, duration_s: float) -> np.ndarray:
    """Decode full short tracks or 3 representative 15-second windows from longer tracks."""
    if duration_s <= 45.0:
        return _decode_pcm_segment(ffmpeg, path, 0.0, max(duration_s, 1.0))
    win = 15.0
    starts = [
        max(0.0, duration_s * 0.20),
        max(0.0, duration_s * 0.50 - win / 2),
        max(0.0, min(duration_s - win, duration_s * 0.78)),
    ]
    chunks = [_decode_pcm_segment(ffmpeg, path, s, win) for s in starts]
    chunks = [c for c in chunks if len(c) > 0]
    return np.concatenate(chunks, axis=0) if chunks else np.zeros((0, 2), dtype=np.float32)


def _hard_clipping_ratio(stereo: np.ndarray) -> float:
    """Count samples belonging to runs of >= 3 consecutive full-scale samples (true digital clipping)."""
    if len(stereo) < 3:
        return 0.0
    clipped = np.abs(stereo) >= 0.998
    run3 = clipped[:-2] & clipped[1:-1] & clipped[2:]
    return float(np.mean(run3))


def analyze_audio_quality(
    path: Path,
    *,
    duration_s: float | None = None,
    channels: int | None = None,
    native_codec: str | None = None,
    native_bitrate_kbps: int | None = None,
) -> dict:
    """Analyze real acoustic quality using STFT spectrum, MDCT hole/flicker detection, stereo, and clipping."""
    from .restore import media_tool, probe

    path = Path(path)
    ffmpeg = media_tool("ffmpeg")
    native_codec = str(native_codec or "")
    if duration_s is None or channels is None or not native_codec or native_bitrate_kbps is None:
        info = probe(path)
        if duration_s is None:
            duration_s = float(info["format"].get("duration") or 0.0)
        audio_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), {})
        if channels is None:
            channels = int(audio_stream.get("channels") or 2)
        if not native_codec:
            native_codec = str(audio_stream.get("codec_name") or "")
        if native_bitrate_kbps is None:
            br = audio_stream.get("bit_rate") or info["format"].get("bit_rate")
            if br:
                try:
                    native_bitrate_kbps = round(int(br) / 1000.0)
                except (ValueError, TypeError):
                    pass

    stereo = _sample_audio(ffmpeg, path, duration_s or 30.0)
    if len(stereo) < 4096:
        raise ValueError("Слишком короткий или пустой аудиопоток для анализа качества.")

    left = stereo[:, 0]
    right = stereo[:, 1]
    mono = 0.5 * (left + right)

    # --- Clipping & dynamics ---
    clipping_ratio = _hard_clipping_ratio(stereo)
    rms = float(np.sqrt(np.mean(mono ** 2)) + 1e-12)
    peak = float(np.max(np.abs(stereo)) + 1e-12)
    crest_factor_db = float(20.0 * np.log10(peak / rms))

    # --- Stereo integrity ---
    norm_l = float(np.linalg.norm(left))
    norm_r = float(np.linalg.norm(right))
    if channels == 1 or norm_l < 1e-9 or norm_r < 1e-9:
        phase_corr = 1.0
        side_db = -90.0
        stereo_mode = "mono"
    else:
        phase_corr = float(np.dot(left, right) / (norm_l * norm_r))
        mid_rms = float(np.sqrt(np.mean((left + right) ** 2)) + 1e-12)
        side_rms = float(np.sqrt(np.mean((left - right) ** 2)) + 1e-12)
        side_db = float(20.0 * np.log10(side_rms / mid_rms))
        if phase_corr < -0.45:
            stereo_mode = "phase_inverted"
        elif side_db < -40.0 and phase_corr > 0.9995:
            stereo_mode = "mono"
        else:
            stereo_mode = "stereo"

    # --- STFT spectral analysis on active loud frames ---
    freqs, _, zxx = stft(mono, fs=SAMPLE_RATE, window="hann", nperseg=2048, noverlap=1024, boundary=None)
    power = np.abs(zxx) ** 2 + 1e-18
    power_db = 10.0 * np.log10(power)

    mid_mask = (freqs >= 500.0) & (freqs <= 3500.0)
    frame_mid_db = np.median(power_db[mid_mask, :], axis=0)
    active_thresh = max(float(np.percentile(frame_mid_db, 40)), float(np.max(frame_mid_db)) - 35.0)
    active = frame_mid_db >= active_thresh
    if int(np.sum(active)) < 8:
        active = np.ones_like(frame_mid_db, dtype=bool)
    act_db = power_db[:, active]

    # 85th percentile spectrum across active frames captures true HF content (hi-hats, harmonics).
    spec_85 = np.percentile(act_db, 85, axis=1)
    ref_mid_db = float(np.median(spec_85[mid_mask]))

    # Measure effective upper spectral cutoff using 250 Hz bands descending from 21.5 kHz.
    band_edges = np.arange(4000.0, 21750.0, 250.0)
    band_vals = []
    band_centers = []
    for lo, hi in zip(band_edges[:-1], band_edges[1:]):
        mask = (freqs >= lo) & (freqs < hi)
        if np.any(mask):
            band_vals.append(float(np.median(spec_85[mask])))
            band_centers.append(0.5 * (lo + hi))
    band_vals_arr = np.array(band_vals)
    band_centers_arr = np.array(band_centers)

    cutoff_threshold = max(ref_mid_db - 48.0, -102.0)
    above = band_vals_arr >= cutoff_threshold
    cutoff_hz = 4000.0
    for idx in range(len(above) - 1, 0, -1):
        if above[idx] and above[idx - 1]:
            cutoff_hz = float(band_centers_arr[idx])
            break

    # Detect true permanent brickwall lowpass cliff (sharp >= 22 dB drop where ALL bands above stay dead).
    brickwall_hz = None
    for idx in range(4, len(band_vals_arr) - 4):
        if band_centers_arr[idx] < 7500.0:
            continue
        before = float(np.median(band_vals_arr[idx - 4:idx]))
        after_local = float(np.median(band_vals_arr[idx + 1:idx + 5]))
        after_all_p85 = float(np.percentile(band_vals_arr[idx + 1:], 85))
        if before >= ref_mid_db - 40.0 and (before - after_local) >= 22.0 and (before - after_all_p85) >= 20.0:
            brickwall_hz = float(band_centers_arr[idx])
            break
    if brickwall_hz is not None and brickwall_hz < cutoff_hz:
        cutoff_hz = brickwall_hz

    # High-frequency detail energy relative to midband (10-16 kHz and 16-19.5 kHz).
    hf_mask = (freqs >= 10000.0) & (freqs <= 16000.0)
    hf_level_db = float(np.median(spec_85[hf_mask])) if np.any(hf_mask) else -120.0
    hf_ratio_db = hf_level_db - ref_mid_db

    uhf_mask = (freqs >= 16000.0) & (freqs <= 19500.0)
    uhf_level_db = float(np.median(spec_85[uhf_mask])) if np.any(uhf_mask) else -120.0
    uhf_ratio_db = uhf_level_db - ref_mid_db

    # --- MDCT spectral holes & HF flicker ("бульканье") ---
    upper_art = min(15500.0, max(8500.0, cutoff_hz - 500.0))
    art_mask = (freqs >= 6000.0) & (freqs <= upper_art)
    if np.sum(art_mask) >= 16 and act_db.shape[1] >= 8:
        hf_patch = act_db[art_mask, :]
        # (a) Spectral holes: bins falling > 28 dB below the per-frame HF median.
        frame_hf_med = np.median(hf_patch, axis=0, keepdims=True)
        hole_ratio = float(np.mean((frame_hf_med - hf_patch) > 28.0))
        # (b) Temporal HF flicker on steady-midband adjacent frames.
        mid_active = frame_mid_db[active]
        steady = np.abs(np.diff(mid_active)) < 3.5
        if np.any(steady):
            hf_diff = np.abs(np.diff(hf_patch, axis=1))[:, steady]
            flicker_ratio = float(np.mean(hf_diff > 18.0))
        else:
            flicker_ratio = 0.0
        artifact_index = float(min(1.0, 0.55 * (hole_ratio / 0.35) + 0.45 * (flicker_ratio / 0.35)))
    else:
        hole_ratio = 1.0
        flicker_ratio = 0.0
        artifact_index = 0.75

    # --- Composite 0..100 quality score ---
    cutoff_pts = 40.0 * float(np.clip((cutoff_hz - 11000.0) / 9500.0, 0.0, 1.0))
    artifact_pts = 24.0 * float(np.clip(1.0 - artifact_index / 0.60, 0.0, 1.0))
    hf_pts = 10.0 * float(np.clip((hf_ratio_db - (-52.0)) / 36.0, 0.0, 1.0))
    uhf_pts = 8.0 * float(np.clip((uhf_ratio_db - (-60.0)) / 35.0, 0.0, 1.0))
    stereo_pts = 8.0 if stereo_mode == "stereo" else (2.0 if stereo_mode == "mono" else 0.0)
    clip_penalty = float(np.clip(clipping_ratio / 0.01, 0.0, 1.0)) * 7.0
    dyn_penalty = 3.0 if crest_factor_db < 4.5 else 0.0
    clean_pts = max(0.0, 10.0 - clip_penalty - dyn_penalty)
    quality_score = round(cutoff_pts + artifact_pts + hf_pts + uhf_pts + stereo_pts + clean_pts, 1)

    codec_low = native_codec.lower()
    low_native_bitrate = False
    if native_bitrate_kbps is not None:
        if "opus" in codec_low:
            low_native_bitrate = native_bitrate_kbps <= 64
        elif any(c in codec_low for c in ("aac", "vorbis")):
            low_native_bitrate = native_bitrate_kbps <= 80
        elif not (codec_low.startswith("pcm_") or codec_low in ("flac", "alac", "wavpack")):
            low_native_bitrate = native_bitrate_kbps <= 96

    reject_reasons = []
    soft_warnings = []
    if rms < 1e-4:
        reject_reasons.append("пустой или беззвучный аудиопоток")
    if brickwall_hz is not None and brickwall_hz < 13000.0:
        reject_reasons.append(f"резкий кодековый обрыв высоких частот ({round(brickwall_hz / 1000.0, 1)} кГц)")
    if artifact_index >= 0.55:
        reject_reasons.append(f"выраженные артефакты сжатия / «бульканье» (индекс {artifact_index:.2f})")
    elif cutoff_hz < 12800.0 and artifact_index >= 0.35:
        reject_reasons.append(
            f"срезаны высокие частоты ({round(cutoff_hz / 1000.0, 1)} кГц) с артефактами сжатия (индекс {artifact_index:.2f})"
        )
    if low_native_bitrate and cutoff_hz < 14000.0:
        reject_reasons.append(
            f"низкий битрейт потока ({native_bitrate_kbps} кбит/с, срез {round(cutoff_hz / 1000.0, 1)} кГц)"
        )
    if clipping_ratio >= 0.015:
        reject_reasons.append(f"сильный клиппинг ({clipping_ratio * 100:.2f}% сэмплов)")
    if stereo_mode == "phase_inverted":
        reject_reasons.append("инвертированная фаза стерео")

    dark_spectrum = bool(cutoff_hz < 12800.0 and not reject_reasons)
    if dark_spectrum:
        soft_warnings.append(
            f"приглушенные высокие частоты ({round(cutoff_hz / 1000.0, 1)} кГц), но без артефактов сжатия"
        )

    return {
        "quality_score": quality_score,
        "acceptable": not reject_reasons,
        "dark_spectrum": dark_spectrum,
        "soft_warnings": soft_warnings,
        "reject_reasons": reject_reasons,
        "cutoff_hz": int(round(cutoff_hz)),
        "brickwall_hz": int(round(brickwall_hz)) if brickwall_hz is not None else None,
        "hf_ratio_db": round(hf_ratio_db, 1),
        "uhf_ratio_db": round(uhf_ratio_db, 1),
        "artifact_index": round(artifact_index, 3),
        "hole_ratio": round(hole_ratio, 3),
        "flicker_ratio": round(flicker_ratio, 3),
        "stereo_mode": stereo_mode,
        "phase_correlation": round(phase_corr, 3),
        "side_db": round(side_db, 1),
        "clipping_ratio": round(clipping_ratio, 5),
        "crest_factor_db": round(crest_factor_db, 1),
        "native_codec": native_codec,
        "native_bitrate_kbps": native_bitrate_kbps,
    }
