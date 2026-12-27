"""Exact-version track discovery across Yandex catalog, SoundCloud, and YouTube."""
from __future__ import annotations

import logging
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

from .exporter import artist_names, base_id, is_upload
from .matching import VERSION_WORDS, normalize, remix_description, similarity, title_core

logger = logging.getLogger("ymexport.sources")

EXTRA_VERSION_WORDS = {
    **VERSION_WORDS,
    "mixed": r"\b(mixed|mix\s+cut)\b",
    "reverb": r"\breverb\w*\b",
    "bass_boosted": r"\b(bass\s*boost\w*|8d\s+audio)\b",
    "dub": r"\bdub(?:\s+mix)?\b",
    "club_mix": r"\bclub\s+mix\b",
    "vip": r"\bvip(?:\s+mix)?\b",
    "demo": r"\bdemo\b",
    "acapella": r"\ba\s*capp?ella\b",
    "loop": r"\b(\d+\s*hour|1\s*hr|looped)\b",
}

NOISE_BRACKETS_RE = re.compile(
    r"[\[(]\s*(?:official\s+(?:audio|video|music\s+video|lyric\s+video|visualizer)"
    r"|audio|lyrics?|visualizer|hd|hq|4k|free\s+(?:download|dl)|out\s+now|premiere"
    r"|full\s+version|explicit|(?:prod\.?|p\.|produced\s+by)\s+[^\])]+|[^\])]*\bexclusive\b[^\])]*)\s*[\])]",
    re.I,
)
BARE_FEAT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+(.+)$", re.I)
PAREN_FEAT_RE = re.compile(r"[\[(]\s*(?:feat\.?|ft\.?|featuring)\s+([^\])]+)[\])]", re.I)
BARE_PROD_RE = re.compile(r"\s+(?:prod\.?(?:\s+by)?)\s+[^(\[]+", re.I)
AUDIO_EXT_RE = re.compile(r"\.(?:mp3|wav|flac|m4a|aac|ogg|opus)\s*$", re.I)
PREFIX_NOISE_RE = re.compile(r"^\s*(?:premiere|exclusive|free\s+download)\s*:\s*", re.I)
UPLOADER_NOISE_RE = re.compile(r"\s*(?:-\s*topic|\[official\]|\(official\)|\bofficial\b)\s*$", re.I)
SEP_RE = re.compile(r"\s+[-–—|]\s+")

TRANSIENT_NET_MARKERS = (
    "unexpected_eof", "ssl", "timed out", "timeout", "connection reset",
    "connection aborted", "remote end closed", "incompleteread", "temporary failure",
    "unable to download api page", "unable to download json metadata",
    "http error 500", "http error 502", "http error 503", "http error 504", "http error 429",
)


def is_transient_network_error(message: str) -> bool:
    low = str(message or "").lower()
    return any(marker in low for marker in TRANSIENT_NET_MARKERS)


def strip_album_brackets(title: str, album: str = "") -> str:
    """Remove bracketed label/album tags (e.g. [BOOTLEG CLUB] for album BOOTLEG CLUB VA 2) before version checks."""
    album_words = set(normalize(album).split())
    if len(album_words) < 2:
        return str(title or "")

    def repl(match: re.Match) -> str:
        inner_words = set(normalize(match.group(0)).split())
        if len(inner_words) >= 2 and inner_words.issubset(album_words):
            return " "
        return match.group(0)

    return re.sub(r"\s+", " ", re.sub(r"\([^)]*\)|\[[^]]*\]", repl, str(title or ""))).strip()


def ext_version_flags(title: str, version: str = "", album: str = "") -> set[str]:
    title_s = strip_album_brackets(str(title or ""), album)
    fragments = re.findall(r"\([^)]*\)|\[[^]]*\]", title_s)
    if re.search(r"\btype\s+beat\b", title_s, re.I):
        fragments.append("type beat")
    fragments += re.findall(r"\s[-–—]\s(.+)$", title_s)
    if re.search(
        r"\b(remix|bootleg|mashup|instrumental|karaoke|acoustic|live|extended|sped\s+up|slowed"
        r"|remaster\w*|mixed|reverb\w*|bass\s*boost\w*|8d\s+audio|acapella|a\s+cappella)(?:\s+\d{4})?$",
        title_s,
        re.I,
    ):
        fragments.append(title_s)
    text = normalize(" ".join([*fragments, str(version or "")]))
    return {name for name, pattern in EXTRA_VERSION_WORDS.items() if re.search(pattern, text)}


def extract_featured_artists(title: str) -> list[str]:
    found = []
    for regex in (PAREN_FEAT_RE, BARE_FEAT_RE):
        for match in regex.finditer(str(title or "")):
            found.extend(split_artists_list(match.group(1)))
    return list(dict.fromkeys(found))


def clean_external_title(raw: str, album: str = "") -> str:
    text = AUDIO_EXT_RE.sub("", str(raw or "")).strip()
    text = strip_album_brackets(PREFIX_NOISE_RE.sub("", text).strip(), album)

    def strip_noise(match: re.Match) -> str:
        frag = match.group(0)
        return frag if ext_version_flags(frag) else " "

    text = NOISE_BRACKETS_RE.sub(strip_noise, text)
    text = BARE_PROD_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def clean_title_core(title: str, version: str = "", album: str = "") -> str:
    cleaned = BARE_FEAT_RE.sub("", clean_external_title(title, album=album))
    return title_core(cleaned, version)


def clean_uploader(raw: str) -> tuple[str, bool]:
    text = str(raw or "").strip()
    is_topic = bool(re.search(r"\s*-\s*topic\s*$", text, re.I))
    cleaned = UPLOADER_NOISE_RE.sub("", text).strip()
    return cleaned, is_topic


def clean_remix_desc(title: str, version: str = "") -> str:
    raw = remix_description(title, version)
    return normalize(re.sub(r"\b(?:mixed|mix\s+cut)\b", " ", raw, flags=re.I))


def numbers_in(text: str) -> list[str]:
    return re.findall(r"\d+", normalize(text))


def split_artists_list(artists) -> list[str]:
    if isinstance(artists, str):
        return [a.strip() for a in re.split(r"\s*[,;&/]\s*|\s+feat\.?\s+|\s+ft\.?\s+", artists, flags=re.I) if a.strip()]
    if isinstance(artists, list):
        out = []
        for item in artists:
            out.extend(split_artists_list(item))
        return out
    return []


def artist_match_score(expected_artists: list[str], candidate_artists: list[str], fallback_text: str = "") -> float:
    if not expected_artists:
        return 0.0
    cand_pool = [a for a in candidate_artists if a]
    norm_fallback = normalize(fallback_text)
    scores = []
    for exp in expected_artists:
        exp_norm = normalize(exp)
        best = max((similarity(exp, c) for c in cand_pool), default=0.0)
        if exp_norm and len(exp_norm) >= 3 and exp_norm in norm_fallback:
            best = max(best, 0.96)
        scores.append(best)
    avg_score = sum(scores) / len(scores)
    # In collaborations (e.g. "Anton Firtich, Af Project"), SoundCloud/YouTube often credits one co-artist.
    if len(expected_artists) > 1 and max(scores) >= 0.92:
        return max(avg_score, 0.86)
    return avg_score


def build_search_queries(source: dict) -> list[str]:
    """Generate progressive multi-variant queries (without Mixed/feat noise, trying co-artists & remix variants)."""
    artists = split_artists_list(source.get("artists") or source.get("artist") or [])
    title = str(source.get("title") or "")
    version = str(source.get("version") or "")
    album = str(source.get("album") or "")
    core = clean_title_core(title, version, album=album)
    remix = clean_remix_desc(title, version)
    non_mixed_ver = re.sub(r"\b(?:mixed|mix\s+cut)\b", "", version, flags=re.I)
    non_mixed_ver = re.sub(r"[\s;,/-]+", " ", non_mixed_ver).strip()
    feat = extract_featured_artists(title)

    suffix = non_mixed_ver or remix
    title_clean = f"{core} {suffix}".strip() if suffix and normalize(suffix) not in normalize(core) else core
    queries: list[str] = []

    if artists and title_clean:
        if len(artists) >= 2:
            queries.append(f"{artists[0]} {artists[1]} {title_clean}")
        queries.append(f"{artists[0]} {title_clean}")
        if len(artists) >= 2:
            queries.append(f"{artists[1]} {title_clean}")
        if remix:
            queries.append(f"{core} {remix}")
        if len(artists) >= 1 and normalize(core) != normalize(title_clean):
            queries.append(f"{artists[0]} {core}")
        if feat:
            queries.append(f"{core} {feat[0]}")
    elif title_clean:
        queries.append(title_clean)

    deduped = []
    seen = set()
    for q in queries:
        norm = normalize(q)
        if norm and norm not in seen:
            seen.add(norm)
            deduped.append(re.sub(r"\s+", " ", q).strip())
    return deduped[:5]


def external_queries(source: dict) -> list[str]:
    return build_search_queries(source)


def score_yandex_candidate(source: dict, candidate: dict, *, allow_unmixed_fallback: bool = False) -> dict | None:
    cid = base_id(candidate.get("id", ""))
    if not cid or cid == base_id(source.get("track_id", "")):
        return None
    if is_upload(candidate):
        return None
    if candidate.get("available") is not True or candidate.get("error"):
        return None

    orig_dur = source.get("duration_ms")
    cand_dur = candidate.get("durationMs")
    if not isinstance(cand_dur, (int, float)) or cand_dur <= 0:
        return None
    has_orig_dur = isinstance(orig_dur, (int, float)) and orig_dur > 0
    orig_album = source.get("album", "")
    sflags = ext_version_flags(source.get("title", ""), source.get("version", ""), album=orig_album)
    cflags = ext_version_flags(candidate.get("title", ""), candidate.get("version", ""), album=orig_album)
    is_mixed_source = "mixed" in sflags

    if has_orig_dur:
        delta_ms = abs(cand_dur - orig_dur)
        max_delta_ms = max(2500.0, min(4000.0, orig_dur * 0.015))
        match_mode = "exact"
        if delta_ms > max_delta_ms:
            if (allow_unmixed_fallback and is_mixed_source and "mixed" not in cflags
                    and orig_dur * 0.85 <= cand_dur <= min(600000.0, orig_dur * 2.5)):
                match_mode = "unmixed_full_version"
            else:
                return None
    else:
        if not (45_000 <= cand_dur <= 900_000):
            return None
        delta_ms = 0.0
        max_delta_ms = 4000.0
        match_mode = "no_duration"

    orig_isrc = normalize(source.get("isrc", ""))
    cand_isrc = normalize(candidate.get("isrc", ""))
    if orig_isrc and cand_isrc:
        if orig_isrc != cand_isrc:
            return None
        isrc_match = True
    else:
        isrc_match = False

    stitle = clean_title_core(source.get("title", ""), source.get("version", ""), album=orig_album)
    ctitle = clean_title_core(candidate.get("title", ""), candidate.get("version", ""), album=orig_album)
    title_score = similarity(stitle, ctitle)
    if numbers_in(stitle) != numbers_in(ctitle):
        return None

    flag_diff = sflags ^ cflags
    if flag_diff:
        if not (allow_unmixed_fallback and flag_diff == {"mixed"} and is_mixed_source):
            return None

    sr = clean_remix_desc(source.get("title", ""), source.get("version", ""))
    cr = clean_remix_desc(candidate.get("title", ""), candidate.get("version", ""))
    if sr and cr and similarity(sr, cr) < 0.85:
        return None
    if bool(sr) != bool(cr):
        return None

    src_artists = split_artists_list(source.get("artists") or source.get("artist") or [])
    cand_artists = artist_names(candidate.get("artists"))
    a_score = artist_match_score(src_artists, cand_artists)

    if not has_orig_dur and not isrc_match:
        if title_score < 0.94 or a_score < 0.90:
            return None
        # Without duration, prevent solo artist from matching an unrelated collab (e.g. 'DK, Вирус' for 'Вирус').
        if cand_artists and any(max((similarity(ca, sa) for sa in src_artists), default=0.0) < 0.85 for ca in cand_artists):
            return None
    elif not isrc_match and (title_score < 0.92 or a_score < 0.85):
        return None

    albums = [a for a in (candidate.get("albums") or []) if isinstance(a, dict) and a.get("id")]
    best_album = albums[0] if albums else {}
    album_score = 0.0
    for alb in albums:
        sc = similarity(orig_album, alb.get("title", ""))
        if sc > album_score:
            album_score = sc
            best_album = alb

    dur_score = (
        max(0.0, 1.0 - delta_ms / max_delta_ms) if match_mode == "exact"
        else (0.70 if match_mode == "no_duration" else 0.50)
    )
    total = 0.40 * title_score + 0.35 * a_score + 0.15 * dur_score + 0.10 * album_score + (0.05 if isrc_match else 0.0)
    return {
        "track_id": cid,
        "album_id": str(best_album.get("id", "")) if best_album else "",
        "album_title": best_album.get("title", "") if best_album else "",
        "cover_uri": best_album.get("coverUri") or candidate.get("coverUri") or "",
        "title": candidate.get("title", ""),
        "version": candidate.get("version", ""),
        "artists": cand_artists,
        "duration_ms": cand_dur,
        "delta_ms": int(delta_ms),
        "isrc_match": isrc_match,
        "match_mode": match_mode,
        "score": round(total, 4),
    }


def find_yandex_replacement(
    client,
    source: dict,
    probe_matches: list[dict] | None = None,
    *,
    allow_unmixed: bool = True,
) -> dict | None:
    """Search Yandex Music catalog for the exact recording (or unmixed version for Mixed cuts) under another ID."""
    candidates: list[dict] = []
    for item in probe_matches or []:
        if isinstance(item, dict) and isinstance(item.get("substituted"), dict):
            candidates.append(item["substituted"])

    queries = build_search_queries(source)
    for idx, query in enumerate(queries[:4]):
        for nocorrect in ((True, False) if idx == 0 else (False,)):
            try:
                candidates.extend(client.search_tracks(query, nocorrect=nocorrect))
            except Exception:
                continue

    modes = (False, True) if allow_unmixed else (False,)
    for unmixed_mode in modes:
        scored = []
        seen_ids = set()
        for cand in candidates:
            res = score_yandex_candidate(source, cand, allow_unmixed_fallback=unmixed_mode)
            if res and res["track_id"] not in seen_ids:
                seen_ids.add(res["track_id"])
                scored.append(res)
        scored.sort(key=lambda r: (r["match_mode"] == "exact", r["isrc_match"], r["score"], -r["delta_ms"]), reverse=True)
        for best in scored[:3]:
            try:
                client.verify_track_playable(best["track_id"])
                return best
            except Exception:
                continue
    return None


def score_external_candidate(
    source: dict,
    entry: dict,
    platform: str,
    *,
    allow_unmixed_fallback: bool = False,
    extra_context: str = "",
) -> dict | None:
    """Strictly verify whether a SoundCloud or YouTube entry matches the exact recording."""
    orig_dur_ms = source.get("duration_ms")
    cand_dur_s = entry.get("duration")
    if not isinstance(cand_dur_s, (int, float)) or cand_dur_s <= 0:
        return None
    if entry.get("is_live"):
        return None

    has_orig_dur = isinstance(orig_dur_ms, (int, float)) and orig_dur_ms > 0
    orig_album = str(source.get("album") or "")
    sflags = ext_version_flags(source.get("title", ""), source.get("version", ""), album=orig_album)
    is_mixed_source = "mixed" in sflags

    if has_orig_dur:
        orig_dur_s = orig_dur_ms / 1000.0
        if orig_dur_s >= 60.0 and cand_dur_s <= 35.0:
            return None
        delta_s = abs(cand_dur_s - orig_dur_s)
        max_delta_s = max(3.5, min(6.0, orig_dur_s * 0.02))
        match_mode = "exact"
        if delta_s > max_delta_s:
            if (allow_unmixed_fallback and is_mixed_source
                    and orig_dur_s * 0.85 <= cand_dur_s <= min(600.0, orig_dur_s * 2.5)):
                match_mode = "unmixed_full_version"
            else:
                return None
    else:
        # Unknown original duration: reject short clips/previews (<55s) and long DJ sets/albums (>12min).
        if not (55.0 <= cand_dur_s <= 720.0):
            return None
        delta_s = 0.0
        max_delta_s = 6.0
        match_mode = "no_duration"

    raw_orig_title = str(entry.get("title") or "")
    raw_title = clean_external_title(raw_orig_title, album=orig_album)
    if not raw_title:
        return None
    uploader_raw = entry.get("uploader") or entry.get("channel") or entry.get("artist") or ""
    uploader_clean, is_topic = clean_uploader(uploader_raw)
    description = str(entry.get("description") or "")
    tags_text = " ".join(str(t) for t in (entry.get("tags") or []) if t)
    auto_generated = is_topic or "auto-generated by youtube" in description.lower()

    stitle = clean_title_core(source.get("title", ""), source.get("version", ""), album=orig_album)
    src_artists = split_artists_list(source.get("artists") or source.get("artist") or [])
    feat_artists = extract_featured_artists(source.get("title", ""))
    sr = clean_remix_desc(source.get("title", ""), source.get("version", ""))

    interpretations = [(split_artists_list(uploader_clean), raw_title)]
    if entry.get("track") and entry.get("artist"):
        interpretations.append((
            split_artists_list(entry["artist"]),
            clean_external_title(entry["track"], album=orig_album),
        ))
    parts = SEP_RE.split(raw_title, maxsplit=1)
    if len(parts) == 2:
        interpretations.append((split_artists_list(parts[0]), parts[1]))
        interpretations.append((split_artists_list(parts[1]), parts[0]))

    best_match = None
    full_context = f"{raw_orig_title} {raw_title} {uploader_clean} {entry.get('artist', '')} {description} {tags_text} {extra_context}"
    norm_full_ctx = normalize(full_context)
    sr_remixer_words = [w for w in sr.split() if w not in ("remix", "ремикс", "bootleg", "mashup", "and") and len(w) >= 3]
    for cand_artists, cand_title in interpretations:
        ctitle = clean_title_core(cand_title, album=orig_album)
        if not ctitle:
            continue
        if numbers_in(stitle) != numbers_in(ctitle):
            continue
        cflags = ext_version_flags(cand_title, album=orig_album)
        flag_diff = sflags ^ cflags
        if flag_diff:
            if flag_diff == {"mixed"} and is_mixed_source and (delta_s <= 1.5 or allow_unmixed_fallback):
                pass
            else:
                continue
        cr = clean_remix_desc(cand_title)
        if sr and cr and similarity(sr, cr) < 0.85:
            # Allow generic "(Remix)" when all remixer names appear in raw title/prod/description context.
            if not (cr in ("remix", "ремикс") and sr_remixer_words and all(w in norm_full_ctx for w in sr_remixer_words)):
                continue
        if bool(sr) != bool(cr):
            continue

        t_score = similarity(stitle, ctitle)
        a_score = artist_match_score(src_artists, cand_artists, fallback_text=full_context)
        if a_score < 0.82 and feat_artists and has_orig_dur:
            feat_score = artist_match_score(feat_artists, cand_artists, fallback_text=full_context)
            if feat_score >= 0.92 and delta_s <= 1.2:
                a_score = max(a_score, 0.85)
        min_t = 0.92 if not has_orig_dur else 0.88
        min_a = 0.88 if not has_orig_dur else 0.82
        if t_score < min_t or a_score < min_a:
            continue

        if match_mode == "exact":
            dur_score = max(0.0, 1.0 - delta_s / max_delta_s)
        elif match_mode == "no_duration":
            # Penalize short ~60s clips so full-length versions always win when duration is unknown.
            dur_score = 0.35 if cand_dur_s < 85.0 else 0.72
        else:
            dur_score = 0.55
        quality_bonus = 0.07 if platform == "bandcamp" else (
            0.06 if (platform == "youtube" and auto_generated) else (
                0.05 if platform == "soundcloud" else 0.0
            )
        )
        mode_penalty = 0.0 if match_mode in ("exact", "no_duration") else -0.15
        score = 0.44 * t_score + 0.34 * a_score + 0.22 * dur_score + quality_bonus + mode_penalty
        if best_match is None or score > best_match["score"]:
            best_match = {
                "platform": platform,
                "url": entry.get("webpage_url") or entry.get("url") or "",
                "id": str(entry.get("id") or ""),
                "title": entry.get("title") or "",
                "uploader": uploader_raw,
                "duration_s": round(cand_dur_s, 3),
                "delta_s": round(delta_s, 3),
                "title_similarity": round(t_score, 4),
                "artist_similarity": round(a_score, 4),
                "auto_generated": auto_generated,
                "thumbnail": entry.get("thumbnail") or "",
                "match_mode": match_mode,
                "score": round(score, 4),
            }
    return best_match


@lru_cache(maxsize=16)
def _cached_executable(name: str, project_root_str: str) -> str | None:
    from .platform_utils import find_executable
    return find_executable(name, project_root=Path(project_root_str))


def _yt_dlp_base_opts(*, use_cookies: bool = False) -> dict:
    from .paths import CONFIG_FILE, PROJECT_ROOT, YOUTUBE_COOKIES_FILE
    from .platform_utils import IS_WINDOWS
    from .storage import read_json_cached

    root_str = str(PROJECT_ROOT)
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 25,
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "extractor_retries": 4,
    }
    node_exe = _cached_executable("node", root_str)
    if node_exe:
        opts["js_runtimes"] = {"node": {"path": node_exe}}
    ffmpeg_exe = _cached_executable("ffmpeg", root_str)
    if ffmpeg_exe:
        opts["ffmpeg_location"] = str(Path(ffmpeg_exe).parent)
    if use_cookies:
        if YOUTUBE_COOKIES_FILE.is_file():
            opts["cookiefile"] = str(YOUTUBE_COOKIES_FILE)
        else:
            try:
                from .pipeline import load_restore_config
                browser = str(load_restore_config(CONFIG_FILE).get("youtube_cookies_browser") or "").strip().lower()
                # Safari does not exist on Windows; ignore safely when config is copied across OSes.
                if browser and not (IS_WINDOWS and browser == "safari"):
                    opts["cookiesfrombrowser"] = (browser,)
            except Exception as exc:
                logger.debug("Не удалось прочитать настройку cookies YouTube: %s", exc)
    return opts


def _is_cookie_load_error(message: str) -> bool:
    low = str(message or "").lower()
    if "operation not permitted" in low:
        return True
    if ("could not find" in low or "could not copy" in low or "failed to decrypt" in low) and "cookie" in low:
        return True
    return "dpapi" in low and ("decrypt" in low or "cookie" in low)


def _ydl_extract_with_retry(url_or_query: str, extra_opts: dict, *, download: bool = False,
                            use_cookies: bool = False, attempts: int = 4, sleep_fn=time.sleep):
    """Run yt-dlp extract_info with fresh sessions, safe cookie fallback, and backoff on SSL/network drops."""
    import yt_dlp

    last_exc = None
    active_cookies = use_cookies
    for attempt in range(attempts):
        opts = {**_yt_dlp_base_opts(use_cookies=active_cookies), **extra_opts}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(url_or_query, download=download)
        except Exception as exc:
            last_exc = exc
            if active_cookies and _is_cookie_load_error(str(exc)):
                active_cookies = False
                continue
            if not is_transient_network_error(str(exc)) or attempt == attempts - 1:
                raise
            sleep_fn(1.2 * (2 ** attempt))
    raise last_exc


def _needs_full_metadata_check(source: dict, entry: dict) -> bool:
    """When flat search has exact title & ultra-tight duration (<=1.2s) but unknown uploader, verify full metadata."""
    orig_dur_ms = source.get("duration_ms") or 0
    cand_dur_s = entry.get("duration") or 0
    if not orig_dur_ms or not cand_dur_s:
        return False
    if abs(cand_dur_s - orig_dur_ms / 1000.0) > 1.2:
        return False
    orig_album = str(source.get("album") or "")
    stitle = clean_title_core(source.get("title", ""), source.get("version", ""), album=orig_album)
    ctitle = clean_title_core(entry.get("title", ""), album=orig_album)
    return bool(stitle and ctitle and similarity(stitle, ctitle) >= 0.92)


def search_bandcamp_tracks(query: str, *, max_results: int = 3) -> list[dict]:
    """Search public free Bandcamp tracks and inspect metadata via yt-dlp's Bandcamp extractor."""
    import urllib.parse
    import urllib.request

    search_url = "https://bandcamp.com/search?" + urllib.parse.urlencode({"q": query, "item_type": "t"})
    html_text = ""
    for attempt in range(3):
        try:
            try:
                from curl_cffi import requests as cffi_requests
                resp = cffi_requests.get(search_url, impersonate="chrome", timeout=15)
                if resp.status_code == 200:
                    html_text = resp.text
                    break
            except ImportError:
                req = urllib.request.Request(
                    search_url,
                    headers={"User-Agent": "Mozilla/5.0", "Connection": "close"},
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    html_text = resp.read(2 * 1024 * 1024).decode("utf-8", errors="ignore")
                    break
        except Exception:
            if attempt < 2:
                time.sleep(1.2 * (2 ** attempt))
    if not html_text:
        return []

    track_urls = list(dict.fromkeys(
        re.findall(r"https://[a-z0-9-]+\.bandcamp\.com/track/[a-z0-9%_.-]+", html_text, flags=re.I)
    ))[:max_results]
    entries = []
    for track_url in track_urls:
        try:
            info = _ydl_extract_with_retry(
                track_url, {"skip_download": True}, download=False, use_cookies=False, attempts=2,
            )
            if isinstance(info, dict) and info.get("duration"):
                entries.append(info)
        except Exception:
            continue
    return entries


def search_external_candidates(
    source: dict,
    *,
    max_per_source: int = 6,
    error_sink: list[str] | None = None,
    include_bandcamp: bool = True,
) -> list[dict]:
    """Search SoundCloud, YouTube (+ Topic studio tracks), and Bandcamp with SSL retry and Mixed fallback."""
    queries = build_search_queries(source)
    if not queries:
        return []

    raw_entries: dict[str, tuple[str, dict]] = {}
    ranked_exact: dict[str, dict] = {}
    net_errors: list[str] = []

    for q_idx, query in enumerate(queries[:4]):
        # Search SoundCloud, YouTube, YouTube Topic, and Bandcamp in parallel per query round.
        tasks: list[tuple[str, str]] = [
            ("soundcloud", f"scsearch{max_per_source}:{query}"),
            ("youtube", f"ytsearch{max_per_source}:{query}"),
        ]
        if q_idx == 0:
            tasks.append(("youtube", f"ytsearch4:{query} topic"))
            if include_bandcamp:
                tasks.append(("bandcamp", query))

        def _run_search(spec: tuple[str, str]) -> tuple[str, list[dict], str]:
            platform, target = spec
            if platform == "bandcamp":
                try:
                    return platform, search_bandcamp_tracks(target, max_results=3), ""
                except Exception as exc:
                    msg = str(exc)
                    return platform, [], (f"{platform}: {msg}" if is_transient_network_error(msg) else "")
            try:
                info = _ydl_extract_with_retry(
                    target,
                    {"extract_flat": True, "skip_download": True},
                    download=False,
                    attempts=4,
                )
                entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)] if isinstance(info, dict) else []
                return platform, entries, ""
            except Exception as exc:
                msg = str(exc)
                return platform, [], (f"{platform}: {msg}" if is_transient_network_error(msg) else "")

        with ThreadPoolExecutor(max_workers=min(4, len(tasks))) as pool:
            round_results = list(pool.map(_run_search, tasks))

        for platform, entries, err in round_results:
            if err:
                net_errors.append(err)
            for entry in entries:
                url = entry.get("webpage_url") or entry.get("url") or ""
                key = f"{platform}:{entry.get('id') or url}"
                if not url:
                    continue
                raw_entries.setdefault(key, (platform, entry))
                scored = score_external_candidate(source, entry, platform, allow_unmixed_fallback=False)
                if scored:
                    old = ranked_exact.get(key)
                    if old is None or scored["score"] > old["score"]:
                        ranked_exact[key] = scored

        sc_exact = sum(1 for c in ranked_exact.values() if c["platform"] in ("soundcloud", "bandcamp") and c["score"] >= 0.95)
        yt_exact = sum(1 for c in ranked_exact.values() if c["platform"] == "youtube" and c["score"] >= 0.95)
        if sc_exact >= 2 or (sc_exact >= 1 and yt_exact >= 1):
            break

    # If no exact match yet, inspect full metadata on up to 3 ultra-tight exact-duration flat hits (e.g. re-uploaders).
    if not ranked_exact:
        inspected = 0
        for key, (platform, entry) in raw_entries.items():
            if inspected >= 3 or not _needs_full_metadata_check(source, entry):
                continue
            inspected += 1
            try:
                full_info = _ydl_extract_with_retry(
                    entry.get("webpage_url") or entry.get("url"),
                    {"skip_download": True},
                    download=False,
                    use_cookies=(platform == "youtube"),
                    attempts=2,
                )
            except Exception as exc:
                if is_transient_network_error(str(exc)):
                    net_errors.append(f"{platform}: {exc}")
                continue
            if isinstance(full_info, dict):
                scored = score_external_candidate(source, full_info, platform, allow_unmixed_fallback=False)
                if scored:
                    ranked_exact[key] = scored

    if ranked_exact:
        return sorted(ranked_exact.values(), key=lambda c: (c["score"], -c["delta_s"]), reverse=True)

    # For (Mixed) DJ compilation cuts, allow exact unmixed full version fallback if exact cut wasn't found.
    orig_album = str(source.get("album") or "")
    if "mixed" in ext_version_flags(source.get("title", ""), source.get("version", ""), album=orig_album):
        ranked_unmixed: dict[str, dict] = {}
        for key, (platform, entry) in raw_entries.items():
            scored = score_external_candidate(source, entry, platform, allow_unmixed_fallback=True)
            if scored:
                old = ranked_unmixed.get(key)
                if old is None or scored["score"] > old["score"]:
                    ranked_unmixed[key] = scored
        if ranked_unmixed:
            return sorted(ranked_unmixed.values(), key=lambda c: (c["score"], -c["delta_s"]), reverse=True)

    if error_sink is not None and net_errors:
        error_sink.extend(net_errors)
    return []


def find_relaxed_external_candidates(source: dict, *, max_results: int = 3) -> list[dict]:
    """Return top relaxed SoundCloud/YouTube candidates for manual user selection when strict matching failed."""
    queries = build_search_queries(source)
    if not queries:
        return []
    orig_album = str(source.get("album") or "")
    stitle = clean_title_core(source.get("title", ""), source.get("version", ""), album=orig_album)
    src_artists = split_artists_list(source.get("artists") or source.get("artist") or [])
    orig_dur_ms = source.get("duration_ms") or 0
    orig_dur_s = orig_dur_ms / 1000.0 if isinstance(orig_dur_ms, (int, float)) and orig_dur_ms > 0 else 0.0

    tasks: list[tuple[str, str]] = [
        ("soundcloud", f"scsearch5:{queries[0]}"),
        ("youtube", f"ytsearch5:{queries[0]}"),
    ]
    if len(queries) > 1:
        tasks.append(("youtube", f"ytsearch4:{queries[1]}"))

    def _fetch(spec: tuple[str, str]) -> tuple[str, list[dict]]:
        platform, target = spec
        try:
            info = _ydl_extract_with_retry(
                target, {"extract_flat": True, "skip_download": True}, download=False, attempts=2,
            )
            entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)] if isinstance(info, dict) else []
            return platform, entries
        except Exception:
            return platform, []

    with ThreadPoolExecutor(max_workers=min(3, len(tasks))) as pool:
        results = list(pool.map(_fetch, tasks))

    ranked: dict[str, dict] = {}
    for platform, entries in results:
        for entry in entries:
            url = str(entry.get("webpage_url") or entry.get("url") or "").strip()
            if not url or not url.startswith(("https://", "http://")):
                continue
            if entry.get("is_live"):
                continue
            cand_dur = entry.get("duration")
            if not isinstance(cand_dur, (int, float)) or not (25.0 <= cand_dur <= 1200.0):
                continue
            raw_title = str(entry.get("title") or "").strip()
            if not raw_title:
                continue
            uploader_raw = str(entry.get("uploader") or entry.get("channel") or entry.get("artist") or "").strip()
            uploader_clean, is_topic = clean_uploader(uploader_raw)
            cleaned = clean_external_title(raw_title, album=orig_album)
            parts = SEP_RE.split(cleaned, maxsplit=1)
            t_candidates = [cleaned] + (parts if len(parts) == 2 else [])
            t_score = max((similarity(stitle, clean_title_core(tc, album=orig_album)) for tc in t_candidates), default=0.0)
            a_score = artist_match_score(
                src_artists,
                split_artists_list(uploader_clean) + (split_artists_list(parts[0]) if len(parts) == 2 else []),
                fallback_text=f"{raw_title} {uploader_clean}",
            ) if src_artists else 0.7
            if t_score < 0.55 and a_score < 0.70:
                continue
            if orig_dur_s > 0:
                diff = abs(cand_dur - orig_dur_s)
                dur_score = max(0.0, 1.0 - diff / max(30.0, orig_dur_s * 0.25))
            else:
                dur_score = 0.7 if cand_dur >= 90.0 else 0.3
            bonus = 0.06 if (platform == "youtube" and is_topic) else (0.04 if platform == "soundcloud" else 0.0)
            score = round(0.48 * t_score + 0.34 * a_score + 0.18 * dur_score + bonus, 4)
            key = f"{platform}:{entry.get('id') or url}"
            old = ranked.get(key)
            if old is None or score > old["score"]:
                ranked[key] = {
                    "platform": platform,
                    "url": url,
                    "title": raw_title,
                    "uploader": uploader_raw,
                    "duration_s": round(float(cand_dur), 1),
                    "score": score,
                }

    ordered = sorted(ranked.values(), key=lambda c: c["score"], reverse=True)
    return ordered[:max(1, int(max_results))]


def download_external_audio(candidate: dict, download_dir: Path, expected_duration_ms: float, probe_fn) -> tuple[Path, dict]:
    """Download audio with yt-dlp (with SSL/network retries) and verify real decoded duration via ffprobe."""
    download_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for old in download_dir.glob("*"):
        if old.is_file():
            old.unlink()

    out_tmpl = str(download_dir / "source.%(ext)s")
    is_yt = candidate.get("platform") == "youtube" or "youtu" in str(candidate.get("url", "")).lower()
    try:
        info = _ydl_extract_with_retry(
            candidate["url"],
            {
                "format": "bestaudio/best",
                "outtmpl": out_tmpl,
                "overwrites": True,
                "writethumbnail": False,
            },
            download=True,
            use_cookies=is_yt,
            attempts=4,
        )
    except Exception as exc:
        if is_yt:
            from .self_update import looks_like_extractor_breakage, maybe_update_ytdlp
            if looks_like_extractor_breakage(str(exc)):
                try:
                    from .pipeline import load_restore_config
                    if load_restore_config().get("auto_update_ytdlp", True):
                        maybe_update_ytdlp(reason="extractor_error")
                except Exception:
                    pass
        raise
    if not isinstance(info, dict):
        raise ValueError("Не удалось получить данные загрузки от yt-dlp.")

    files = sorted(
        p for p in download_dir.glob("source.*")
        if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))
    )
    if not files:
        raise ValueError("Аудиофайл не сохранился после загрузки.")
    audio_path = files[0]
    probed = probe_fn(audio_path)
    actual_dur_s = float(probed["format"].get("duration", "inf"))
    expected_s = float(expected_duration_ms or 0) / 1000.0
    if candidate.get("match_mode") == "manual_url":
        valid_dur = 5.0 <= actual_dur_s <= 1800.0
    elif candidate.get("match_mode") == "no_duration" or expected_s <= 0:
        cand_s = float(candidate.get("duration_s") or 0)
        valid_dur = (30.0 <= actual_dur_s <= 900.0) and (cand_s <= 0 or abs(actual_dur_s - cand_s) <= 10.0)
    elif candidate.get("match_mode") == "unmixed_full_version":
        valid_dur = expected_s * 0.85 <= actual_dur_s <= min(600.0, expected_s * 2.5)
    else:
        max_delta_s = max(3.5, min(6.0, expected_s * 0.02))
        valid_dur = abs(actual_dur_s - expected_s) <= max_delta_s
    if not valid_dur:
        audio_path.unlink(missing_ok=True)
        raise ValueError(
            f"Длительность скачанного файла ({actual_dur_s:.1f} с) не совпадает с оригиналом ({expected_s:.1f} с)."
        )
    thumb = info.get("thumbnail") or candidate.get("thumbnail") or ""
    if candidate.get("platform") == "soundcloud" and isinstance(thumb, str):
        thumb = re.sub(r"-large(\.[a-z]+)$", r"-t500x500\1", thumb)
    return audio_path, {
        **candidate,
        "webpage_url": info.get("webpage_url") or candidate["url"],
        "thumbnail": thumb,
        "actual_duration_s": round(actual_dur_s, 3),
        "audio_info": probed,
    }


def _humanize_download_error(raw: str) -> str:
    text = str(raw or "").strip()
    low = text.lower()
    if "sign in to confirm" in low or "not a bot" in low or "cookies" in low:
        return "YouTube запросил авторизацию (нужны cookies в .local/youtube-cookies.txt или youtube_cookies_browser)."
    if "drm protected" in low:
        return "На SoundCloud запись защищена DRM и не скачивается."
    if is_transient_network_error(text):
        return "Временный обрыв сети/SSL при обращении к SoundCloud или YouTube (повторится автоматически)."
    if "unavailable" in low or "private video" in low or "members-only" in low:
        return "Источник на YouTube/SoundCloud недоступен или скрыт автором."
    if "длительность скачанного файла" in low:
        return text
    if not text:
        return "Не удалось скачать аудиофайл из внешнего источника."
    return re.sub(r"^ERROR:\s*", "", text).splitlines()[0][:220]


def _interleave_by_platform(candidates: list[dict]) -> list[dict]:
    """Ensure top candidates from both SoundCloud and YouTube are evaluated instead of one platform starving the other."""
    buckets: dict[str, list[dict]] = {}
    for cand in candidates:
        buckets.setdefault(cand.get("platform") or "other", []).append(cand)
    order = sorted(buckets.keys(), key=lambda p: buckets[p][0].get("score", 0.0), reverse=True)
    interleaved = []
    idx = 0
    while True:
        added = False
        for platform in order:
            if idx < len(buckets[platform]):
                interleaved.append(buckets[platform][idx])
                added = True
        if not added:
            break
        idx += 1
    return interleaved


def select_best_external_audio(
    candidates: list[dict],
    download_root: Path,
    expected_duration_ms: float,
    probe_fn,
    *,
    max_evaluate: int = 3,
    max_attempts: int = 6,
    analyze_fn=None,
    notify=print,
) -> tuple[Path | None, dict | None, list[dict], str]:
    """Download top matching candidates, run spectral quality analysis, and pick the cleanest rip."""
    if analyze_fn is None:
        from .audio_quality import analyze_audio_quality as analyze_fn

    download_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    evaluated: list[tuple[Path, dict, dict, float]] = []
    errors: list[str] = []
    ordered = _interleave_by_platform(candidates)

    for idx, cand in enumerate(ordered[:max_attempts]):
        if len(evaluated) >= max_evaluate:
            break
        cand_dir = download_root / f"cand_{idx}"
        try:
            audio_path, dl_meta = download_external_audio(cand, cand_dir, expected_duration_ms, probe_fn)
            audio_stream = next(
                (s for s in dl_meta["audio_info"].get("streams", []) if s.get("codec_type") == "audio"),
                {},
            )
            br_raw = audio_stream.get("bit_rate") or dl_meta["audio_info"].get("format", {}).get("bit_rate")
            br_kbps = None
            if br_raw:
                try:
                    br_kbps = round(int(br_raw) / 1000.0)
                except (ValueError, TypeError):
                    br_kbps = None
            quality = analyze_fn(
                audio_path,
                duration_s=dl_meta["actual_duration_s"],
                channels=int(audio_stream.get("channels") or 2),
                native_codec=str(audio_stream.get("codec_name") or ""),
                native_bitrate_kbps=br_kbps,
            )
        except Exception as exc:
            friendly = _humanize_download_error(str(exc))
            if friendly not in errors:
                errors.append(friendly)
            shutil.rmtree(cand_dir, ignore_errors=True)
            continue

        dur_penalty = (
            0.5 * abs(dl_meta["actual_duration_s"] - expected_duration_ms / 1000.0)
            if expected_duration_ms else 0.0
        )
        rank_score = (
            quality["quality_score"]
            + 4.0 * float(cand.get("score") or 0.0)
            - dur_penalty
        )
        evaluated.append((audio_path, dl_meta, quality, rank_score))
        notify(
            f"  Вариант #{len(evaluated)} ({cand['platform']}): оценка {quality['quality_score']}/100, "
            f"срез {quality['cutoff_hz'] / 1000:.1f} кГц, артефакты {quality['artifact_index']:.2f}, "
            f"{quality['stereo_mode']}"
        )
        if (quality["acceptable"] and quality["quality_score"] >= 92.0
                and quality["cutoff_hz"] >= 19500 and quality["artifact_index"] <= 0.12
                and quality["stereo_mode"] == "stereo"):
            break

    if not evaluated:
        return None, None, [], "; ".join(errors[:2])

    evaluated.sort(key=lambda item: (bool(item[2]["acceptable"]), item[3]), reverse=True)
    winner_path, winner_meta, winner_quality, _ = evaluated[0]

    for path, _, _, _ in evaluated[1:]:
        shutil.rmtree(path.parent, ignore_errors=True)

    summary = [
        {
            "platform": meta["platform"],
            "url": meta.get("webpage_url") or meta["url"],
            "quality_score": q["quality_score"],
            "cutoff_hz": q["cutoff_hz"],
            "artifact_index": q["artifact_index"],
            "stereo_mode": q["stereo_mode"],
            "acceptable": q["acceptable"],
        }
        for _, meta, q, _ in evaluated
    ]
    winner_meta = {**winner_meta, "audio_quality": {**winner_quality, "candidates_compared": len(evaluated)}}
    if not winner_quality["acceptable"]:
        winner_meta["rejected_file"] = str(winner_path)
        return None, winner_meta, summary, "; ".join(winner_quality.get("reject_reasons") or [])
    return winner_path, winner_meta, summary, ""
