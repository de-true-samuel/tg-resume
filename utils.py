"""Shared formatting and logging utilities for tg-resume."""

from __future__ import annotations

import logging
from pathlib import Path

_SIZE_UNITS = ("B", "KiB", "MiB", "GiB", "TiB")


def format_bytes(num_bytes: int) -> str:
    """Format a byte count using human-readable binary (IEC) units."""
    if num_bytes < 0:
        raise ValueError("num_bytes must be non-negative.")
    if num_bytes < 1024:
        return f"{num_bytes} B"

    value = float(num_bytes)
    for unit in _SIZE_UNITS[1:]:
        value /= 1024.0
        if value < 1024.0 or unit == _SIZE_UNITS[-1]:
            return f"{value:.2f} {unit}"
    return f"{value:.2f} {_SIZE_UNITS[-1]}"


def format_duration(seconds: float | None) -> str:
    """Format a duration in seconds as HH:MM:SS or MM:SS."""
    if seconds is None or seconds < 0:
        return "unknown"

    total_seconds = int(round(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def setup_logging(
    log_file: Path | None = None,
    level: int = logging.INFO,
) -> logging.Logger:
    """Configure and return the application logger."""
    logger = logging.getLogger("tg_resume")
    logger.setLevel(level)
    logger.propagate = False

    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    if log_file is not None:
        resolved = log_file.expanduser().resolve()
        resolved.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(resolved, encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    return logger
