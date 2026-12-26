"""Text normalization, fuzzy similarity, and version-flag helpers for track matching."""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

VERSION_WORDS = {
    "type_beat": r"\btype\s+beat\b",
    "remix": r"\b(remix|ремикс|bootleg|mashup)\b",
    "live": r"\b(live|concert|концерт|концертная)\b",
    "cover": r"\b(cover|кавер|tribute)\b",
    "instrumental": r"\b(instrumental|инструментал)\b",
    "karaoke": r"\b(karaoke|караоке)\b",
    "acoustic": r"\b(acoustic|акустическая|акустика)\b",
    "remaster": r"\b(remaster\w*|ремастер\w*)\b",
    "radio_edit": r"\bradio\s+(edit|mix|version)\b",
    "extended": r"\bextended\b",
    "sped_up": r"\b(sped\s*up|speed\s*up|nightcore)\b",
    "slowed": r"\b(slowed|slowed\s+down)\b",
}


def normalize(value) -> str:
    value = unicodedata.normalize("NFKD", str(value or "")).casefold().replace("ё", "е")
    value = "".join(c for c in value if not unicodedata.combining(c))
    value = value.replace("&", " and ")
    return " ".join(re.findall(r"[^\W_]+", value, re.UNICODE))


def similarity(a, b) -> float:
    a, b = normalize(a), normalize(b)
    if not a or not b:
        return 0.0
    ordered = SequenceMatcher(None, a, b).ratio()
    words = SequenceMatcher(None, " ".join(sorted(a.split())), " ".join(sorted(b.split()))).ratio()
    return max(ordered, words)


def version_flags(title, version="") -> set[str]:
    title = str(title or "")
    fragments = re.findall(r"\([^)]*\)|\[[^]]*\]", title)
    if re.search(r"\btype\s+beat\b", title, re.I):
        fragments.append("type beat")
    fragments += re.findall(r"\s[-–]\s(.+)$", title)
    if re.search(
        r"\b(remix|bootleg|mashup|instrumental|karaoke|acoustic|live|extended|sped\s+up|slowed|remaster\w*)(?:\s+\d{4})?$",
        title,
        re.I,
    ):
        fragments.append(title)
    text = normalize(" ".join([*fragments, str(version or "")]))
    return {name for name, pattern in VERSION_WORDS.items() if re.search(pattern, text)}


def title_core(title, version="") -> str:
    text = str(title or "")
    text = re.sub(r"[\[(]\s*(?:feat\.?|ft\.?|featuring)\s+[^\])]+[\])]", "", text, flags=re.I)

    def group(match):
        return (
            " "
            if version_flags(match.group()) or re.search(r"original\s+(mix|version)", match.group(), re.I)
            else match.group()
        )

    text = re.sub(r"\([^)]*\)|\[[^]]*\]", group, text)
    if version:
        text = re.sub(re.escape(str(version)), " ", text, flags=re.I)
    text = re.sub(
        r"\b(?:official\s+audio|official\s+music\s+video|official\s+video|lyrics\s+video)\b",
        " ",
        text,
        flags=re.I,
    )
    return normalize(text)


def remix_description(title, version="") -> str:
    if version and "remix" in version_flags("", version):
        return normalize(version)
    for group in re.findall(r"\([^)]*\)|\[[^]]*\]", str(title or "")):
        if "remix" in version_flags(group):
            return normalize(group)
    return ""
