"""Shared JSON persistence, mtime caching, cross-platform file locking, and token reading."""
from __future__ import annotations

import copy
import json
import logging
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from .paths import TOKEN_FILE
from .platform_utils import file_lock
from .transport import ApiError, dump_json

logger = logging.getLogger("ymexport.storage")

_JSON_CACHE: dict[Path, tuple[int, int, dict]] = {}
_JSON_CACHE_LOCK = Lock()


class LockBusyError(ApiError):
    """Raised when a long-running Vault operation lock is held by another process."""


def read_json(path: Path, default: dict | None = None) -> dict:
    """Safely read a JSON object from disk, returning a fresh default dict on missing/corrupt file."""
    fallback = {} if default is None else copy.deepcopy(default)
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else fallback
    except (FileNotFoundError, ValueError, OSError):
        return fallback


def read_json_cached(path: Path, default: dict | None = None) -> dict:
    """Read a JSON object with in-memory (mtime_ns, size) cache. Caller must not mutate returned dict."""
    resolved = Path(path).resolve()
    try:
        st = resolved.stat()
    except OSError:
        with _JSON_CACHE_LOCK:
            _JSON_CACHE.pop(resolved, None)
        return {} if default is None else copy.deepcopy(default)

    key_mtime = st.st_mtime_ns
    key_size = st.st_size
    with _JSON_CACHE_LOCK:
        cached = _JSON_CACHE.get(resolved)
        if cached is not None and cached[0] == key_mtime and cached[1] == key_size:
            return cached[2]

    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {} if default is None else copy.deepcopy(default)
    except (FileNotFoundError, ValueError, OSError):
        return {} if default is None else copy.deepcopy(default)

    with _JSON_CACHE_LOCK:
        _JSON_CACHE[resolved] = (key_mtime, key_size, data)
    return data


def invalidate_json_cache(path: Path | None = None) -> None:
    with _JSON_CACHE_LOCK:
        if path is None:
            _JSON_CACHE.clear()
        else:
            _JSON_CACHE.pop(Path(path).resolve(), None)


@contextmanager
def blocking_file_lock(lock_path: Path, *, timeout: float = 15.0, poll_interval: float = 0.02):
    """Cross-platform blocking exclusive lock built on non-blocking file_lock with bounded wait."""
    deadline = time.monotonic() + max(0.1, float(timeout))
    while True:
        try:
            with file_lock(lock_path):
                yield
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise LockBusyError(f"Файл {Path(lock_path).name} занят другим процессом.") from None
            time.sleep(poll_interval)


def _lock_for_json(path: Path) -> Path:
    p = Path(path)
    return p.parent / f".{p.name}.lock"


def update_json_locked(
    path: Path,
    mutator,
    *,
    default: dict | None = None,
    compact: bool = False,
    timeout: float = 15.0,
) -> dict:
    """Atomically read-modify-write a JSON object under an exclusive file lock."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with blocking_file_lock(_lock_for_json(target), timeout=timeout):
        data = read_json(target, default=default)
        updated = mutator(data)
        result = data if updated is None else updated
        dump_json(target, result, compact=compact)
        invalidate_json_cache(target)
        return result


def read_yandex_token(token_path: Path = TOKEN_FILE) -> str:
    """Canonical Yandex OAuth token loader with validation."""
    path = Path(token_path)
    if not path.exists():
        raise ApiError(
            "Сначала выполни вход в Яндекс Музыку: python3 -m ymexport login "
            "(или открой Vault.command / Vault.cmd)."
        )
    data = read_json(path)
    token = data.get("access_token")
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ApiError("Локальный токен Яндекса отсутствует или поврежден.")
    return token
