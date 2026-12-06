"""Unit tests for Phase 1 shared models, exceptions, and utilities."""

from __future__ import annotations

import logging
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from models import (
    AppConfig,
    AuthError,
    ConfigError,
    DEFAULT_CHUNK_SIZE,
    DownloadInterruptedError,
    DownloadPlan,
    DownloadResult,
    FinalizeError,
    FinishResult,
    InsufficientSpaceError,
    LocalFileAnalysis,
    LocalFileError,
    RemoteMediaError,
    RemoteMediaInfo,
    ResumeError,
    SizeMismatchError,
    SourceParseError,
    TelegramSource,
)
from utils import format_bytes, format_duration, setup_logging


def test_exception_hierarchy() -> None:
    subclasses = (
        ConfigError,
        AuthError,
        LocalFileError,
        InsufficientSpaceError,
        SourceParseError,
        RemoteMediaError,
        SizeMismatchError,
        DownloadInterruptedError,
        FinalizeError,
    )
    for exc_cls in subclasses:
        assert issubclass(exc_cls, ResumeError)


def test_insufficient_space_error_attributes() -> None:
    err = InsufficientSpaceError("short", required_bytes=200, available_bytes=100)
    assert str(err) == "short"
    assert err.required_bytes == 200
    assert err.available_bytes == 100


def test_app_config_validation_and_immutability() -> None:
    cfg = AppConfig(api_id=12345, api_hash="abc123")
    assert cfg.chunk_size == DEFAULT_CHUNK_SIZE
    assert cfg.connections == 1

    with pytest.raises(FrozenInstanceError):
        cfg.connections = 2  # type: ignore[misc]

    with pytest.raises(ConfigError):
        AppConfig(api_id=0, api_hash="abc")

    with pytest.raises(ConfigError):
        AppConfig(api_id=123, api_hash="   ")

    with pytest.raises(ConfigError):
        AppConfig(api_id=123, api_hash="abc", chunk_size=1024)

    with pytest.raises(ConfigError):
        AppConfig(api_id=123, api_hash="abc", connections=5)


def test_telegram_source_and_dataclasses(tmp_path: Path) -> None:
    src = TelegramSource(chat=-1001234567890, message_id=42, topic_id=7, raw_input="link")
    assert src.message_id == 42

    with pytest.raises(SourceParseError):
        TelegramSource(chat="channel", message_id=0)

    media = RemoteMediaInfo(
        file_name="clip.mp4",
        total_size=10_000,
        mime_type="video/mp4",
        duration_sec=12.5,
        width=1920,
        height=1080,
        dc_id=2,
        message_ref=src,
    )
    local = LocalFileAnalysis(path=tmp_path / "clip.mp4.part", current_size=5000, is_part_file=True)
    plan = DownloadPlan(
        local_path=local.path,
        final_path=tmp_path / "clip.mp4",
        start_offset=5000,
        aligned_offset=4096,
        skip_leading_bytes=904,
        total_size=media.total_size,
        remaining_bytes=5000,
    )
    dl_res = DownloadResult(
        file_path=local.path,
        bytes_written=5000,
        final_size=10_000,
        completed=True,
        interrupted=False,
    )
    fin_res = FinishResult(
        output_path=plan.final_path,
        final_size=10_000,
        remuxed=True,
        verified_duration_sec=12.5,
    )
    assert dl_res.completed and fin_res.remuxed


def test_format_bytes() -> None:
    assert format_bytes(0) == "0 B"
    assert format_bytes(512) == "512 B"
    assert format_bytes(1024) == "1.00 KiB"
    assert format_bytes(1024 * 1024) == "1.00 MiB"
    assert format_bytes(2 * 1024**3) == "2.00 GiB"

    with pytest.raises(ValueError):
        format_bytes(-1)


def test_format_duration() -> None:
    assert format_duration(None) == "unknown"
    assert format_duration(-5) == "unknown"
    assert format_duration(65) == "01:05"
    assert format_duration(3661) == "01:01:01"


def test_setup_logging_with_file(tmp_path: Path) -> None:
    log_path = tmp_path / "logs" / "run.log"
    logger = setup_logging(log_file=log_path, level=logging.INFO)
    logger.info("phase 1 test log entry")

    for handler in list(logger.handlers):
        handler.flush()
        handler.close()
        logger.removeHandler(handler)

    assert log_path.exists()
    assert "phase 1 test log entry" in log_path.read_text(encoding="utf-8")
