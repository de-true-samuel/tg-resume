"""Unit and integration tests for Phase 5 finalization and FFmpeg remuxing."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from finisher import finalize_video
from models import DownloadPlan, FinalizeError, RemoteMediaInfo, SizeMismatchError, TelegramSource


def _make_plan_and_remote(
    local_path: Path,
    final_path: Path,
    total_size: int,
) -> tuple[DownloadPlan, RemoteMediaInfo]:
    src = TelegramSource(chat="chan", message_id=1)
    remote = RemoteMediaInfo(
        file_name=final_path.name,
        total_size=total_size,
        mime_type="video/mp4" if final_path.suffix == ".mp4" else "video/x-matroska",
        duration_sec=10.0,
        width=1280,
        height=720,
        dc_id=2,
        message_ref=src,
    )
    plan = DownloadPlan(
        local_path=local_path,
        final_path=final_path,
        start_offset=total_size,
        aligned_offset=total_size,
        skip_leading_bytes=0,
        total_size=total_size,
        remaining_bytes=0,
    )
    return plan, remote


def test_finalize_size_mismatch_raises(tmp_path: Path) -> None:
    part = tmp_path / "clip.mp4.part"
    part.write_bytes(b"12345")
    plan, remote = _make_plan_and_remote(part, tmp_path / "clip.mp4", total_size=100)

    with pytest.raises(SizeMismatchError):
        finalize_video(plan, remote)


def test_finalize_missing_ffmpeg_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    part = tmp_path / "clip.mp4.part"
    part.write_bytes(b"A" * 100)
    final = tmp_path / "clip.mp4"
    plan, remote = _make_plan_and_remote(part, final, total_size=100)

    monkeypatch.setattr(shutil, "which", lambda _: None)

    result = finalize_video(plan, remote, remux=True)
    assert result.remuxed is False
    assert result.output_path == final
    assert result.final_size == 100
    assert final.exists()
    assert not part.exists()


def test_finalize_mp4_faststart_and_mkv_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured_cmds: list[list[str]] = []

    def fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in {"ffmpeg", "ffprobe"} else None

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(cmd)
        if "ffmpeg" in cmd[0]:
            Path(cmd[-1]).write_bytes(b"REMUXED_DATA")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        probe_json = json.dumps(
            {
                "streams": [{"codec_type": "video"}],
                "format": {"duration": "12.34", "size": "12"},
            }
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=probe_json, stderr="")

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "run", fake_run)

    # MP4 gets -movflags +faststart
    mp4_part = tmp_path / "movie.mp4.part"
    mp4_part.write_bytes(b"RAW" * 20)
    mp4_final = tmp_path / "movie.mp4"
    plan_mp4, remote_mp4 = _make_plan_and_remote(mp4_part, mp4_final, total_size=60)
    res_mp4 = finalize_video(plan_mp4, remote_mp4, remux=True)

    assert res_mp4.remuxed is True
    assert res_mp4.verified_duration_sec == pytest.approx(12.34)
    assert res_mp4.output_path == mp4_final
    assert not mp4_part.exists()
    assert "-movflags" in captured_cmds[0]
    assert "+faststart" in captured_cmds[0]

    # MKV omits -movflags
    captured_cmds.clear()
    mkv_file = tmp_path / "episode.mkv"
    mkv_file.write_bytes(b"MKV" * 20)
    plan_mkv, remote_mkv = _make_plan_and_remote(mkv_file, mkv_file, total_size=60)
    res_mkv = finalize_video(plan_mkv, remote_mkv, remux=True, keep_raw_backup=True)

    assert res_mkv.remuxed is True
    assert "-movflags" not in captured_cmds[0]
    assert (tmp_path / "episode.raw.mkv").exists()


def test_finalize_ffmpeg_failure_and_ffprobe_failure_preserve_raw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")

    part = tmp_path / "bad.mp4.part"
    part.write_bytes(b"RAW_BYTES")
    final = tmp_path / "bad.mp4"
    plan, remote = _make_plan_and_remote(part, final, total_size=9)

    # Case 1: ffmpeg exits non-zero
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="moov error"),
    )
    with pytest.raises(FinalizeError):
        finalize_video(plan, remote)
    assert part.exists()
    assert not final.exists()
    assert not (tmp_path / ".bad.remuxing.mp4").exists()

    # Case 2: ffmpeg succeeds, ffprobe reports zero streams
    def fake_run_bad_probe(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "ffmpeg" in cmd[0]:
            Path(cmd[-1]).write_bytes(b"BAD_REMUX")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"streams": [], "format": {}}), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run_bad_probe)
    with pytest.raises(FinalizeError):
        finalize_video(plan, remote)
    assert part.exists()
    assert not (tmp_path / ".bad.remuxing.mp4").exists()


def test_finalize_avoids_overwriting_existing_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _: None)

    existing = tmp_path / "video.mp4"
    existing.write_bytes(b"EXISTING")
    part = tmp_path / "video.mp4.part"
    part.write_bytes(b"NEW_DATA")

    plan, remote = _make_plan_and_remote(part, existing, total_size=8)
    result = finalize_video(plan, remote, remux=False)

    assert result.output_path == tmp_path / "video (1).mp4"
    assert existing.read_bytes() == b"EXISTING"
    assert result.output_path.read_bytes() == b"NEW_DATA"


@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="FFmpeg not on PATH")
def test_finalize_real_ffmpeg_remux(tmp_path: Path) -> None:
    raw_mp4 = tmp_path / "real.mp4.part"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=160x120:d=1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-f",
            "mp4",
            str(raw_mp4),
        ],
        check=True,
        capture_output=True,
    )
    final_mp4 = tmp_path / "real.mp4"
    plan, remote = _make_plan_and_remote(raw_mp4, final_mp4, total_size=raw_mp4.stat().st_size)
    result = finalize_video(plan, remote, remux=True)

    assert result.remuxed is True
    assert result.output_path == final_mp4
    assert result.verified_duration_sec is not None and result.verified_duration_sec > 0.5
