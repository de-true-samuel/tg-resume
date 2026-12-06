"""End-to-end orchestration and CLI tests for Phase 6 (main.py)."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console
from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo

import main
from models import AuthError, InsufficientSpaceError
from tests.test_downloader import FakeDownloaderClient


def _make_video_message(size: int, filename: str = "demo.mp4") -> Any:
    doc = SimpleNamespace(
        size=size,
        mime_type="video/mp4",
        dc_id=2,
        attributes=[
            DocumentAttributeFilename(file_name=filename),
            DocumentAttributeVideo(duration=2, w=160, h=120),
        ],
    )
    media = SimpleNamespace(document=doc)
    return SimpleNamespace(document=doc, media=media)


class FakeAuthContext:
    def __init__(self, client: Any = None, *, error: Exception | None = None) -> None:
        self._client = client
        self._error = error

    async def __aenter__(self) -> Any:
        if self._error is not None:
            raise self._error
        return self._client

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def test_cli_end_to_end_no_remux_and_interactive_prompts(tmp_path: Path) -> None:
    full_data = bytes((i * 41) % 256 for i in range(180_000))
    part_path = tmp_path / "lecture.mp4.part"
    part_path.write_bytes(full_data[:50_000])

    client = FakeDownloaderClient(
        full_data,
        message=_make_video_message(len(full_data), "lecture.mp4"),
    )
    console = Console(record=True, force_terminal=False)

    # Simulate drag-and-drop quoted file path and link entered interactively
    prompts = iter([f'"{part_path}"', "https://t.me/my_channel/42"])
    code = main.run_cli(
        ["--no-remux", "--chunk-size", "65536", "--connections", "2"],
        console=console,
        input_fn=lambda _: next(prompts),
        auth_manager_factory=lambda *a, **kw: FakeAuthContext(client),
        credential_resolver=lambda **kw: (12345, "hash"),
    )

    assert code == main.EXIT_OK
    final_path = tmp_path / "lecture.mp4"
    assert final_path.exists()
    assert not part_path.exists()
    assert hashlib.sha256(final_path.read_bytes()).hexdigest() == hashlib.sha256(full_data).hexdigest()
    assert "Video completed successfully!" in console.export_text()


def test_cli_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    part_path = tmp_path / "clip.mp4.part"
    part_path.write_bytes(b"A" * 5_000)
    console = Console(record=True, force_terminal=False)

    # 1. Invalid Telegram link -> EXIT_INVALID_INPUT (2)
    assert (
        main.run_cli(
            ["-f", str(part_path), "-l", "https://example.com/bad"],
            console=console,
        )
        == main.EXIT_INVALID_INPUT
    )

    # 2. Missing local file -> EXIT_RUNTIME_ERROR (1)
    assert (
        main.run_cli(
            ["-f", str(tmp_path / "missing.mp4"), "-l", "https://t.me/chan/1"],
            console=console,
        )
        == main.EXIT_RUNTIME_ERROR
    )

    # 3. Auth failure -> EXIT_AUTH_ERROR (3)
    assert (
        main.run_cli(
            ["-f", str(part_path), "-l", "https://t.me/chan/1"],
            console=console,
            auth_manager_factory=lambda *a, **kw: FakeAuthContext(error=AuthError("bad code")),
            credential_resolver=lambda **kw: (12345, "hash"),
        )
        == main.EXIT_AUTH_ERROR
    )

    # 4. Disk space failure -> EXIT_DISK_SPACE_ERROR (5)
    full_data = b"X" * 100_000
    client = FakeDownloaderClient(full_data, message=_make_video_message(len(full_data)))

    def fake_short_disk(*args: Any, **kwargs: Any) -> tuple[int, int]:
        raise InsufficientSpaceError("disk full", required_bytes=200_000, available_bytes=100)

    monkeypatch.setattr(main, "check_disk_space", fake_short_disk)
    assert (
        main.run_cli(
            ["-f", str(part_path), "-l", "https://t.me/chan/1"],
            console=console,
            auth_manager_factory=lambda *a, **kw: FakeAuthContext(client),
            credential_resolver=lambda **kw: (12345, "hash"),
        )
        == main.EXIT_DISK_SPACE_ERROR
    )


def test_cli_interrupt_exit_code_and_resume_hint(tmp_path: Path) -> None:
    full_data = bytes((i * 13) % 256 for i in range(180_000))
    part_path = tmp_path / "paused.mp4.part"
    part_path.write_bytes(full_data[:10_000])

    client = FakeDownloaderClient(
        full_data,
        message=_make_video_message(len(full_data), "paused.mp4"),
        stream_script=[{"fail_at_chunk": 1, "error": KeyboardInterrupt()}],
    )
    console = Console(record=True, force_terminal=False)

    code = main.run_cli(
        ["-f", str(part_path), "-l", "https://t.me/c/123456/99", "--chunk-size", "65536"],
        console=console,
        auth_manager_factory=lambda *a, **kw: FakeAuthContext(client),
        credential_resolver=lambda **kw: (12345, "hash"),
    )

    assert code == main.EXIT_INTERRUPTED
    output_text = console.export_text()
    assert "Download Paused" in output_text
    assert "tg-resume -f" in output_text


@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="FFmpeg not on PATH")
def test_cli_end_to_end_real_ffmpeg_truncated_video_resume(tmp_path: Path) -> None:
    reference_mp4 = tmp_path / "reference.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=160x120:rate=15:duration=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(reference_mp4),
        ],
        check=True,
        capture_output=True,
    )

    full_bytes = reference_mp4.read_bytes()
    split_at = (len(full_bytes) // 2) + 123  # Intentionally non-4KB aligned
    partial_file = tmp_path / "broken_dl.mp4.part"
    partial_file.write_bytes(full_bytes[:split_at])

    client = FakeDownloaderClient(
        full_bytes,
        message=_make_video_message(len(full_bytes), "broken_dl.mp4"),
    )
    console = Console(record=True, force_terminal=False)

    code = main.run_cli(
        ["-f", str(partial_file), "-l", "https://t.me/c/123456/7", "--probe", "--chunk-size", "65536"],
        console=console,
        auth_manager_factory=lambda *a, **kw: FakeAuthContext(client),
        credential_resolver=lambda **kw: (12345, "hash"),
    )

    assert code == main.EXIT_OK
    completed_mp4 = tmp_path / "broken_dl.mp4"
    assert completed_mp4.exists()
    assert not partial_file.exists()
    text = console.export_text()
    assert "Probe:" in text
    assert "Yes (FFmpeg copy)" in text
