"""Post-download size verification, FFmpeg container remuxing, and atomic finalization."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path

from models import DownloadPlan, FinalizeError, FinishResult, RemoteMediaInfo, SizeMismatchError
from utils import format_bytes

logger = logging.getLogger("tg_resume.finisher")

_FASTSTART_SUFFIXES = {".mp4", ".mov", ".m4v"}


def _resolve_non_colliding_path(target_path: Path) -> Path:
    if not target_path.exists():
        return target_path
    counter = 1
    while True:
        candidate = target_path.with_name(f"{target_path.stem} ({counter}){target_path.suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def _verify_with_ffprobe(media_path: Path, ffprobe_bin: str) -> float | None:
    """Validate that the remuxed file has valid streams and positive duration."""
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_entries",
        "format=duration,size",
        "-show_streams",
        "-of",
        "json",
        str(media_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30.0, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise FinalizeError(f"Failed to execute ffprobe on '{media_path}': {exc}") from exc

    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
        raise FinalizeError(f"ffprobe verification failed for '{media_path}': {err}")

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise FinalizeError(f"Could not parse ffprobe JSON output: {exc}") from exc

    streams = payload.get("streams") or []
    media_streams = [s for s in streams if s.get("codec_type") in {"video", "audio"}]
    if not media_streams:
        raise FinalizeError(f"Remuxed file '{media_path}' contains no valid video or audio streams.")

    duration_raw = (payload.get("format") or {}).get("duration")
    if duration_raw is None:
        return None
    try:
        duration_val = float(duration_raw)
    except (TypeError, ValueError) as exc:
        raise FinalizeError(f"Invalid duration reported by ffprobe: {duration_raw!r}") from exc

    if duration_val <= 0:
        raise FinalizeError(f"Remuxed file '{media_path}' has non-positive duration ({duration_val}s).")

    return duration_val


def _build_ffmpeg_command(ffmpeg_bin: str, source_path: Path, temp_out: Path, target_suffix: str) -> list[str]:
    cmd = [
        ffmpeg_bin,
        "-y",
        "-v",
        "error",
        "-i",
        str(source_path),
        "-c",
        "copy",
    ]
    if target_suffix.lower() in _FASTSTART_SUFFIXES:
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(temp_out))
    return cmd


def finalize_video(
    plan: DownloadPlan,
    remote: RemoteMediaInfo,
    remux: bool = True,
    keep_raw_backup: bool = False,
) -> FinishResult:
    """Verify completed byte size, remux container with FFmpeg, and commit final file."""
    if not plan.local_path.exists():
        raise FinalizeError(f"Downloaded file missing at '{plan.local_path}'.")

    actual_size = plan.local_path.stat().st_size
    if actual_size != remote.total_size:
        raise SizeMismatchError(
            f"Final size verification failed: expected {format_bytes(remote.total_size)} "
            f"({remote.total_size} bytes), got {format_bytes(actual_size)} ({actual_size} bytes)."
        )

    plan.final_path.parent.mkdir(parents=True, exist_ok=True)
    target_path = (
        _resolve_non_colliding_path(plan.final_path)
        if plan.local_path != plan.final_path
        else plan.final_path
    )

    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")

    if not remux or ffmpeg_bin is None:
        if remux and ffmpeg_bin is None:
            logger.warning("FFmpeg not found on PATH; skipping remux and keeping raw completed video.")

        if plan.local_path != target_path:
            if keep_raw_backup:
                shutil.copy2(plan.local_path, target_path)
            else:
                os.replace(plan.local_path, target_path)

        verified_duration: float | None = None
        if ffprobe_bin is not None:
            try:
                verified_duration = _verify_with_ffprobe(target_path, ffprobe_bin)
            except FinalizeError as exc:
                logger.warning("Optional ffprobe check after non-remux finish failed: %s", exc)

        return FinishResult(
            output_path=target_path,
            final_size=target_path.stat().st_size,
            remuxed=False,
            verified_duration_sec=verified_duration,
        )

    temp_out = target_path.with_name(f".{target_path.stem}.remuxing{target_path.suffix}")
    cmd = _build_ffmpeg_command(ffmpeg_bin, plan.local_path, temp_out, target_path.suffix)
    logger.info("Remuxing container with FFmpeg: %s", " ".join(cmd))

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        temp_out.unlink(missing_ok=True)
        raise FinalizeError(f"Failed to launch FFmpeg: {exc}") from exc

    if proc.returncode != 0 or not temp_out.exists() or temp_out.stat().st_size == 0:
        stderr_text = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
        temp_out.unlink(missing_ok=True)
        raise FinalizeError(f"FFmpeg remux failed (raw file preserved at '{plan.local_path}'): {stderr_text}")

    verified_duration = None
    if ffprobe_bin is not None:
        try:
            verified_duration = _verify_with_ffprobe(temp_out, ffprobe_bin)
        except FinalizeError:
            temp_out.unlink(missing_ok=True)
            raise

    if keep_raw_backup and plan.local_path == target_path:
        backup_path = _resolve_non_colliding_path(
            target_path.with_name(f"{target_path.stem}.raw{target_path.suffix}")
        )
        os.replace(plan.local_path, backup_path)

    os.replace(temp_out, target_path)

    if plan.local_path != target_path and not keep_raw_backup and plan.local_path.exists():
        plan.local_path.unlink()

    final_size = target_path.stat().st_size
    return FinishResult(
        output_path=target_path,
        final_size=final_size,
        remuxed=True,
        verified_duration_sec=verified_duration,
    )
