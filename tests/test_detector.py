"""Unit tests for Phase 3 local file inspection, disk checks, and download planning."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections import namedtuple
from pathlib import Path

import pytest

from detector import analyze_local_file, build_download_plan, check_disk_space
from models import (
    InsufficientSpaceError,
    LocalFileError,
    REMUX_OVERHEAD_MARGIN_BYTES,
    RemoteMediaInfo,
    SizeMismatchError,
    TelegramSource,
)


def _make_remote(total_size: int = 20_000, file_name: str = "movie.mp4", mime_type: str = "video/mp4") -> RemoteMediaInfo:
    return RemoteMediaInfo(
        file_name=file_name,
        total_size=total_size,
        mime_type=mime_type,
        duration_sec=60.0,
        width=1280,
        height=720,
        dc_id=2,
        message_ref=TelegramSource(chat="channel", message_id=10),
    )


def test_analyze_local_file_basic_and_errors(tmp_path: Path) -> None:
    missing = tmp_path / "missing.mp4"
    with pytest.raises(LocalFileError):
        analyze_local_file(missing)

    with pytest.raises(LocalFileError):
        analyze_local_file(tmp_path)

    part_file = tmp_path / "video.mp4.part"
    part_file.write_bytes(b"A" * 10_000)

    analysis = analyze_local_file(part_file)
    assert analysis.path == part_file.resolve()
    assert analysis.current_size == 10_000
    assert analysis.is_part_file is True
    assert analysis.probe_error is None

    mp4_file = tmp_path / "video.mp4"
    mp4_file.write_bytes(b"B" * 4096)
    assert analyze_local_file(mp4_file).is_part_file is False


def test_analyze_local_file_probe_missing_ffprobe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    part_file = tmp_path / "video.mp4.part"
    part_file.write_bytes(b"A" * 1024)
    monkeypatch.setattr(shutil, "which", lambda name: None)

    analysis = analyze_local_file(part_file, probe_frames=True)
    assert analysis.last_valid_pts is None
    assert analysis.probe_error is not None
    assert "not installed" in analysis.probe_error


def test_analyze_local_file_probe_packets_and_moov_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    part_file = tmp_path / "video.mkv.part"
    part_file.write_bytes(b"A" * 5000)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffprobe")

    sample_json = json.dumps(
        {
            "packets": [
                {"pts_time": "0.000000", "pos": "100", "size": "1500"},
                {"pts_time": "1.250000", "pos": "1600", "size": "2400"},
            ]
        }
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, stdout=sample_json, stderr=""),
    )
    analysis = analyze_local_file(part_file, probe_frames=True)
    assert analysis.last_valid_pts == pytest.approx(1.25)
    assert analysis.last_valid_byte_end == 4000
    assert analysis.probe_error is None

    # Simulate non-faststart MP4 missing moov atom
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 1, stdout="", stderr="[mov,mp4] moov atom not found"
        ),
    )
    moov_analysis = analyze_local_file(part_file, probe_frames=True)
    assert moov_analysis.last_valid_pts is None
    assert moov_analysis.probe_error is not None
    assert "moov atom" in moov_analysis.probe_error


def test_check_disk_space(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
    monkeypatch.setattr(shutil, "disk_usage", lambda _: DiskUsage(total=100_000_000, used=50_000_000, free=25_000_000))

    req, avail = check_disk_space(tmp_path, remaining_bytes=5_000_000, total_size=10_000_000, will_remux=False)
    assert req == 5_000_000
    assert avail == 25_000_000

    # With remux: 5M + 10M + 10MiB (~25.48M) > 25M -> raises
    with pytest.raises(InsufficientSpaceError) as exc_info:
        check_disk_space(tmp_path, remaining_bytes=5_000_000, total_size=10_000_000, will_remux=True)

    assert exc_info.value.required_bytes == 5_000_000 + 10_000_000 + REMUX_OVERHEAD_MARGIN_BYTES
    assert exc_info.value.available_bytes == 25_000_000


def test_build_download_plan_alignment_and_filenames(tmp_path: Path) -> None:
    # Unaligned partial file (10_000 bytes -> aligned 8192, skip 1808)
    part_path = tmp_path / "episode.mkv.part"
    part_path.write_bytes(b"X" * 10_000)
    analysis = analyze_local_file(part_path)
    remote = _make_remote(total_size=20_000, file_name="episode.mkv", mime_type="video/x-matroska")

    plan = build_download_plan(analysis, remote)
    assert plan.start_offset == 10_000
    assert plan.aligned_offset == 8192
    assert plan.skip_leading_bytes == 1808
    assert plan.remaining_bytes == 10_000
    assert plan.final_path == (tmp_path / "episode.mkv").resolve()

    # Exact 4096-aligned partial file without embedded extension (clip.part -> clip.mp4)
    bare_part = tmp_path / "clip.part"
    bare_part.write_bytes(b"Y" * 8192)
    bare_plan = build_download_plan(analyze_local_file(bare_part), _make_remote(total_size=8192))
    assert bare_plan.aligned_offset == 8192
    assert bare_plan.skip_leading_bytes == 0
    assert bare_plan.remaining_bytes == 0
    assert bare_plan.final_path == (tmp_path / "clip.mp4").resolve()

    # Custom output override takes precedence
    custom_out = tmp_path / "custom" / "final_video.mp4"
    override_plan = build_download_plan(analysis, remote, output_override=custom_out)
    assert override_plan.final_path == custom_out.resolve()


def test_build_download_plan_oversized_local_raises(tmp_path: Path) -> None:
    oversized = tmp_path / "too_big.mp4"
    oversized.write_bytes(b"Z" * 25_000)
    analysis = analyze_local_file(oversized)

    with pytest.raises(SizeMismatchError):
        build_download_plan(analysis, _make_remote(total_size=20_000))
