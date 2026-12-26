"""Centralized rotating file logging setup for Vault."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .paths import MONITORING_DIR

DEFAULT_LOG_FILE = MONITORING_DIR / "vault.log"
_CONFIGURED_LOG_FILES: set[Path] = set()


def get_logger(name: str = "ymexport") -> logging.Logger:
    return logging.getLogger(name)


def configure_logging(
    log_file: Path | None = DEFAULT_LOG_FILE,
    *,
    level: int = logging.INFO,
    max_bytes: int = 2 * 1024 * 1024,
    backup_count: int = 6,
) -> logging.Logger:
    """Attach a UTF-8 RotatingFileHandler (5-7 backups) to the root 'ymexport' logger once per path."""
    root_logger = logging.getLogger("ymexport")
    root_logger.setLevel(level)
    if log_file is None:
        return root_logger

    resolved = Path(log_file).resolve()
    if resolved in _CONFIGURED_LOG_FILES:
        return root_logger

    try:
        resolved.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        handler = RotatingFileHandler(
            resolved,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
        )
        root_logger.addHandler(handler)
        _CONFIGURED_LOG_FILES.add(resolved)
    except OSError:
        # Never crash CLI or tests if log directory is read-only.
        pass
    return root_logger


def rotate_file_logs(log_path: Path, *, keep: int = 6) -> None:
    """Rotate a standalone text log file (e.g. scheduled-run.log -> .1 .. .keep) before opening it."""
    path = Path(log_path)
    if not path.is_file() or path.stat().st_size == 0:
        return
    keep = max(1, int(keep))
    oldest = path.with_name(f"{path.name}.{keep}")
    oldest.unlink(missing_ok=True)
    for idx in range(keep - 1, 0, -1):
        src = path.with_name(f"{path.name}.{idx}")
        dst = path.with_name(f"{path.name}.{idx + 1}")
        if src.is_file():
            try:
                src.replace(dst)
            except OSError:
                pass
    try:
        path.replace(path.with_name(f"{path.name}.1"))
    except OSError:
        pass
