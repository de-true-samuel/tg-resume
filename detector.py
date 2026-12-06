"""Local partial video file analysis, disk space checks, and download planning."""

from __future__ import annotations

import json
import logging
import mimetypes
import shutil
import subprocess
from pathlib import Path

from models import (
    DownloadPlan,
    InsufficientSpaceError,
    LocalFileAnalysis,
    LocalFileError,
    MTPROTO_OFFSET_ALIGN,
    REMUX_OVERHEAD_MARGIN_BYTES,
    RemoteMediaInfo,
    SizeMismatchError,
)
from utils import format_bytes

logger = logging.getLogger("tg_resume.detector")

PART_SUFFIXES = {".part", ".partial", ".tmp"}

_MIME_EXT_OVERRIDES = {
    "video/mp4": ".mp4",
    "video/x-matroska": ".mkv",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
}


def _probe_last_valid_packet(
    file_path: Path,
    ffprobe_bin: str,
    timeout_sec: float = 30.0,
) -> tuple[float | None, int | None, str | None]:
    """Inspect packets with ffprobe to find the last valid timestamp and byte offset."""
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "packet=pts_time,pos,size",
        "-of",
        "json",
        str(file_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, None, f"ffprobe failed to execute: {exc}"

    stderr_text = (proc.stderr or "").strip()
    if proc.returncode != 0 and not (proc.stdout or "").strip():
        if "moov atom not found" in stderr_text.lower():
            return (
                None,
                None,
                "Container index (moov atom) not yet downloaded; falling back to byte-size resume.",
            )
        return None, None, stderr_text or f"ffprobe exited with code {proc.returncode}"

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        return None, None, f"Failed to parse ffprobe output: {exc}"

    packets = payload.get("packets") or []
    last_pts: float | None = None
    last_byte_end: int | None = None

    for pkt in packets:
        pts_raw = pkt.get("pts_time")
        if pts_raw is not None and pts_raw != "N/A":
            try:
                last_pts = float(pts_raw)
            except (TypeError, ValueError):
                pass

        pos_raw = pkt.get("pos")
        size_raw = pkt.get("size")
        if pos_raw is not None and size_raw is not None:
            try:
                pos_val = int(pos_raw)
                size_val = int(size_raw)
                if pos_val >= 0 and size_val > 0:
                    last_byte_end = pos_val + size_val
            except (TypeError, ValueError):
                pass

    if last_pts is None and last_byte_end is None and stderr_text:
        return None, None, stderr_text

    return last_pts, last_byte_end, None


def analyze_local_file(
    file_path: Path,
    probe_frames: bool = False,
) -> LocalFileAnalysis:
    """Validate the partial local file and measure its current byte size."""
    resolved = file_path.expanduser().resolve()
    if not resolved.exists():
        raise LocalFileError(f"Local file not found: {resolved}")
    if not resolved.is_file():
        raise LocalFileError(f"Path is not a regular file: {resolved}")

    try:
        with resolved.open("r+b"):
            pass
    except PermissionError as exc:
        raise LocalFileError(
            f"Cannot open '{resolved}' for read/write (permission denied or locked by another program): {exc}"
        ) from exc
    except OSError as exc:
        raise LocalFileError(f"Failed to access local file '{resolved}': {exc}") from exc

    current_size = resolved.stat().st_size
    is_part_file = resolved.suffix.lower() in PART_SUFFIXES

    last_pts: float | None = None
    last_byte_end: int | None = None
    probe_error: str | None = None

    if probe_frames:
        ffprobe_bin = shutil.which("ffprobe")
        if ffprobe_bin is None:
            probe_error = "ffprobe is not installed or not on PATH; skipping frame inspection."
        else:
            last_pts, last_byte_end, probe_error = _probe_last_valid_packet(resolved, ffprobe_bin)

    logger.debug(
        "Analyzed local file %s: size=%d, is_part=%s, last_pts=%s",
        resolved,
        current_size,
        is_part_file,
        last_pts,
    )
    return LocalFileAnalysis(
        path=resolved,
        current_size=current_size,
        is_part_file=is_part_file,
        last_valid_pts=last_pts,
        last_valid_byte_end=last_byte_end,
        probe_error=probe_error,
    )


def check_disk_space(
    target_dir: Path,
    remaining_bytes: int,
    total_size: int,
    will_remux: bool,
) -> tuple[int, int]:
    """Verify sufficient disk space exists for remaining download and optional remux."""
    if remaining_bytes < 0 or total_size < 0:
        raise ValueError("Byte counts must be non-negative.")

    remux_bytes = (total_size + REMUX_OVERHEAD_MARGIN_BYTES) if will_remux else 0
    required_bytes = remaining_bytes + remux_bytes

    resolved_dir = target_dir.expanduser().resolve()
    try:
        available_bytes = shutil.disk_usage(resolved_dir).free
    except OSError as exc:
        raise LocalFileError(f"Unable to check free disk space in '{resolved_dir}': {exc}") from exc

    if available_bytes < required_bytes:
        raise InsufficientSpaceError(
            f"Insufficient disk space in '{resolved_dir}': "
            f"need {format_bytes(required_bytes)}, available {format_bytes(available_bytes)}.",
            required_bytes=required_bytes,
            available_bytes=available_bytes,
        )

    return required_bytes, available_bytes


def _infer_video_extension(remote: RemoteMediaInfo) -> str:
    remote_suffix = Path(remote.file_name).suffix
    if remote_suffix:
        return remote_suffix
    mime = (remote.mime_type or "").split(";")[0].strip().lower()
    if mime in _MIME_EXT_OVERRIDES:
        return _MIME_EXT_OVERRIDES[mime]
    guessed = mimetypes.guess_extension(mime) if mime else None
    return guessed or ".mp4"


def build_download_plan(
    analysis: LocalFileAnalysis,
    remote: RemoteMediaInfo,
    output_override: Path | None = None,
    chunk_align: int = MTPROTO_OFFSET_ALIGN,
) -> DownloadPlan:
    """Compute aligned byte offsets and final output path for resuming the download."""
    if chunk_align <= 0:
        raise ValueError("chunk_align must be positive.")

    if analysis.current_size > remote.total_size:
        raise SizeMismatchError(
            f"Local file ({format_bytes(analysis.current_size)}, {analysis.current_size} bytes) "
            f"is larger than Telegram's file ({format_bytes(remote.total_size)}, {remote.total_size} bytes)."
        )

    start_offset = analysis.current_size
    aligned_offset = (start_offset // chunk_align) * chunk_align
    skip_leading_bytes = start_offset - aligned_offset
    remaining_bytes = remote.total_size - start_offset

    if output_override is not None:
        final_path = output_override.expanduser().resolve()
    elif analysis.is_part_file:
        stripped = analysis.path.with_suffix("")
        if stripped.suffix:
            final_path = stripped
        else:
            final_path = stripped.with_suffix(_infer_video_extension(remote))
    else:
        final_path = analysis.path

    return DownloadPlan(
        local_path=analysis.path,
        final_path=final_path,
        start_offset=start_offset,
        aligned_offset=aligned_offset,
        skip_leading_bytes=skip_leading_bytes,
        total_size=remote.total_size,
        remaining_bytes=remaining_bytes,
    )
