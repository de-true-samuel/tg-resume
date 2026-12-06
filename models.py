"""Shared data contracts, constants, and exception hierarchy for tg-resume."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MTPROTO_OFFSET_ALIGN = 4096
DEFAULT_CHUNK_SIZE = 524_288  # 512 KiB (safe MTProto upload.getFile chunk size)
VALID_CHUNK_SIZES = (65_536, 131_072, 262_144, 524_288)
REMUX_OVERHEAD_MARGIN_BYTES = 10_485_760  # 10 MiB safety margin for container remuxing

DEFAULT_SESSION_DIR = Path.home() / ".tg-resume"
DEFAULT_SESSION_PATH = DEFAULT_SESSION_DIR / "tg_resume.session"


class ResumeError(Exception):
    """Base exception for all tg-resume operational errors."""


class ConfigError(ResumeError):
    """Raised when configuration or Telegram API credentials are missing or invalid."""


class AuthError(ResumeError):
    """Raised when Telegram authentication or session initialization fails."""


class LocalFileError(ResumeError):
    """Raised when the local partial video file is missing, locked, or unreadable."""


class InsufficientSpaceError(ResumeError):
    """Raised when available disk space cannot accommodate remaining download and remux."""

    def __init__(
        self,
        message: str,
        *,
        required_bytes: int | None = None,
        available_bytes: int | None = None,
    ) -> None:
        super().__init__(message)
        self.required_bytes = required_bytes
        self.available_bytes = available_bytes


class SourceParseError(ResumeError):
    """Raised when a Telegram message link or chat/message reference cannot be parsed."""


class RemoteMediaError(ResumeError):
    """Raised when the target Telegram message is inaccessible or has no downloadable video."""


class SizeMismatchError(ResumeError):
    """Raised when local file size exceeds remote size or fails post-download verification."""


class DownloadInterruptedError(ResumeError):
    """Raised when a download stops mid-stream after flushing partial progress."""


class FinalizeError(ResumeError):
    """Raised when FFmpeg remuxing or post-remux verification fails."""


@dataclass(frozen=True)
class AppConfig:
    """Runtime configuration for a tg-resume execution."""

    api_id: int
    api_hash: str
    session_path: Path = DEFAULT_SESSION_PATH
    chunk_size: int = DEFAULT_CHUNK_SIZE
    connections: int = 1
    remux: bool = True
    probe_frames: bool = False
    keep_raw_backup: bool = False
    log_file: Path | None = None

    def __post_init__(self) -> None:
        if self.api_id <= 0:
            raise ConfigError("api_id must be a positive integer.")
        if not self.api_hash or not self.api_hash.strip():
            raise ConfigError("api_hash must be a non-empty string.")
        if self.chunk_size not in VALID_CHUNK_SIZES:
            valid = ", ".join(str(size) for size in VALID_CHUNK_SIZES)
            raise ConfigError(f"chunk_size must be one of: {valid}.")
        if not 1 <= self.connections <= 4:
            raise ConfigError("connections must be between 1 and 4.")


@dataclass(frozen=True)
class TelegramSource:
    """Normalized reference to a specific Telegram message."""

    chat: int | str
    message_id: int
    topic_id: int | None = None
    raw_input: str = ""

    def __post_init__(self) -> None:
        if self.message_id <= 0:
            raise SourceParseError("message_id must be a positive integer.")


@dataclass(frozen=True)
class RemoteMediaInfo:
    """Metadata for a remote video/document resolved from a Telegram message."""

    file_name: str
    total_size: int
    mime_type: str
    duration_sec: float | None
    width: int | None
    height: int | None
    dc_id: int
    message_ref: TelegramSource
    media_handle: Any = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class LocalFileAnalysis:
    """Inspection result for the user's partial local video file."""

    path: Path
    current_size: int
    is_part_file: bool
    last_valid_pts: float | None = None
    last_valid_byte_end: int | None = None
    probe_error: str | None = None


@dataclass(frozen=True)
class DownloadPlan:
    """Computed byte offsets and destination paths for resuming a download."""

    local_path: Path
    final_path: Path
    start_offset: int
    aligned_offset: int
    skip_leading_bytes: int
    total_size: int
    remaining_bytes: int


@dataclass(frozen=True)
class DownloadResult:
    """Outcome summary produced by the byte-range downloader."""

    file_path: Path
    bytes_written: int
    final_size: int
    completed: bool
    interrupted: bool


@dataclass(frozen=True)
class FinishResult:
    """Outcome summary produced after size verification and FFmpeg finalization."""

    output_path: Path
    final_size: int
    remuxed: bool
    verified_duration_sec: float | None
