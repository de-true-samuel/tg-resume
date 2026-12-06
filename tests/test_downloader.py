"""Unit tests for Phase 4 Telegram link parsing, metadata fetch, and byte-range resume."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telethon.errors import ChannelPrivateError, FloodWaitError
from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo

from detector import analyze_local_file, build_download_plan
from downloader import download_missing_bytes, fetch_remote_media, parse_telegram_source
from models import RemoteMediaError, SourceParseError, TelegramSource


class FakeStream:
    """Async iterator yielding slices from a payload buffer with optional fault injection."""

    def __init__(
        self,
        payload: bytes,
        *,
        offset: int,
        chunk_size: int,
        fail_at_chunk: int | None = None,
        error_to_raise: BaseException | None = None,
        delay_sec: float = 0.0,
    ) -> None:
        self._payload = payload
        self._pos = offset
        self._chunk_size = chunk_size
        self._fail_at_chunk = fail_at_chunk
        self._error_to_raise = error_to_raise
        self._delay_sec = delay_sec
        self._yielded = 0
        self.closed = False

    def __aiter__(self) -> FakeStream:
        return self

    async def __anext__(self) -> bytes:
        if self._delay_sec > 0:
            await asyncio.sleep(self._delay_sec)

        if self._fail_at_chunk is not None and self._yielded == self._fail_at_chunk and self._error_to_raise is not None:
            err = self._error_to_raise
            self._error_to_raise = None
            raise err

        if self._pos >= len(self._payload):
            raise StopAsyncIteration

        end = min(self._pos + self._chunk_size, len(self._payload))
        chunk = self._payload[self._pos : end]
        self._pos = end
        self._yielded += 1
        return chunk

    async def close(self) -> None:
        self.closed = True


class FakeDownloaderClient:
    """Minimal Telethon client stub for testing fetch_remote_media and iter_download."""

    def __init__(
        self,
        payload: bytes,
        *,
        message: Any = None,
        entity_error: Exception | None = None,
        stream_script: list[dict[str, Any]] | None = None,
        delay_by_offset: dict[int, float] | None = None,
    ) -> None:
        self.payload = payload
        self.message = message
        self.entity_error = entity_error
        self.stream_script = stream_script or []
        self.delay_by_offset = delay_by_offset or {}
        self.requested_offsets: list[int] = []

    async def get_input_entity(self, chat: int | str) -> str:
        if self.entity_error is not None:
            raise self.entity_error
        return f"entity:{chat}"

    async def get_messages(self, entity: str, ids: int) -> Any:
        return self.message

    def iter_download(
        self,
        file: Any,
        *,
        offset: int = 0,
        request_size: int = 65536,
        chunk_size: int | None = None,
        file_size: int | None = None,
    ) -> FakeStream:
        self.requested_offsets.append(offset)
        step_chunk = chunk_size or request_size
        script_opts = self.stream_script.pop(0) if self.stream_script else {}
        return FakeStream(
            self.payload,
            offset=offset,
            chunk_size=step_chunk,
            fail_at_chunk=script_opts.get("fail_at_chunk"),
            error_to_raise=script_opts.get("error"),
            delay_sec=self.delay_by_offset.get(offset, 0.0),
        )


def _make_sample_message(size: int, name: str = "demo.mp4") -> Any:
    doc = SimpleNamespace(
        size=size,
        mime_type="video/mp4",
        dc_id=2,
        attributes=[
            DocumentAttributeFilename(file_name=name),
            DocumentAttributeVideo(duration=45, w=1920, h=1080),
        ],
    )
    media = SimpleNamespace(document=doc)
    return SimpleNamespace(document=doc, media=media)


def test_parse_telegram_source_formats() -> None:
    priv = parse_telegram_source(link="https://t.me/c/1234567890/321?single")
    assert priv.chat == -1001234567890
    assert priv.message_id == 321
    assert priv.topic_id is None

    priv_topic = parse_telegram_source(link="t.me/c/987654321/15/99")
    assert priv_topic.chat == -100987654321
    assert priv_topic.topic_id == 15
    assert priv_topic.message_id == 99

    pub = parse_telegram_source(link="https://t.me/my_channel/42")
    assert pub.chat == "my_channel"
    assert pub.message_id == 42

    pub_topic = parse_telegram_source(link="https://t.me/my_channel/8/42")
    assert pub_topic.chat == "my_channel"
    assert pub_topic.topic_id == 8
    assert pub_topic.message_id == 42

    direct_user = parse_telegram_source(chat="@some_chat", message_id=12)
    assert direct_user.chat == "some_chat"
    assert direct_user.message_id == 12

    direct_id = parse_telegram_source(chat="-100555666", message_id=77)
    assert direct_id.chat == -100555666
    assert direct_id.message_id == 77


@pytest.mark.parametrize(
    "kwargs",
    [
        {"link": "https://example.com/abc/123"},
        {"link": "https://t.me/joinchat/AAAAAE"},
        {"link": "https://t.me/c/12345"},
        {"chat": None, "message_id": 10},
        {"chat": "my_channel", "message_id": None},
    ],
)
def test_parse_telegram_source_invalid(kwargs: dict[str, Any]) -> None:
    with pytest.raises(SourceParseError):
        parse_telegram_source(**kwargs)


async def test_fetch_remote_media_success_and_errors() -> None:
    src = TelegramSource(chat="demo_chan", message_id=10)
    msg = _make_sample_message(size=123_456, name="lecture.mp4")
    client = FakeDownloaderClient(b"", message=msg)

    info = await fetch_remote_media(client, src)
    assert info.file_name == "lecture.mp4"
    assert info.total_size == 123_456
    assert info.mime_type == "video/mp4"
    assert info.duration_sec == 45.0
    assert info.width == 1920
    assert info.height == 1080
    assert info.dc_id == 2

    # Private channel error
    priv_client = FakeDownloaderClient(b"", entity_error=ChannelPrivateError(request=None))
    with pytest.raises(RemoteMediaError):
        await fetch_remote_media(priv_client, src)

    # Missing message
    empty_client = FakeDownloaderClient(b"", message=None)
    with pytest.raises(RemoteMediaError):
        await fetch_remote_media(empty_client, src)

    # Non-video/text-only message
    text_client = FakeDownloaderClient(b"", message=SimpleNamespace(document=None, media=None))
    with pytest.raises(RemoteMediaError):
        await fetch_remote_media(text_client, src)


async def test_download_sequential_unaligned_and_retries(tmp_path: Path) -> None:
    # 210,000 bytes deterministic payload
    full_data = bytes((i * 37) % 256 for i in range(210_000))
    partial_len = 70_000  # Not a multiple of 4096 (17 * 4096 = 69632, skip = 368)
    part_file = tmp_path / "sample.mp4.part"
    part_file.write_bytes(full_data[:partial_len])

    src = TelegramSource(chat="demo_chan", message_id=10)
    client = FakeDownloaderClient(
        full_data,
        message=_make_sample_message(len(full_data), "sample.mp4"),
        stream_script=[
            {"fail_at_chunk": 1, "error": FloodWaitError(request=None, capture=2)},
            {"fail_at_chunk": 1, "error": OSError("temporary socket reset")},
        ],
    )
    remote = await fetch_remote_media(client, src)
    plan = build_download_plan(analyze_local_file(part_file), remote)

    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    result = await download_missing_bytes(
        client,
        remote,
        plan,
        chunk_size=65_536,
        connections=1,
        sleep_fn=fake_sleep,
        show_progress=False,
    )

    assert result.completed is True
    assert result.interrupted is False
    assert result.bytes_written == len(full_data) - partial_len
    assert result.final_size == len(full_data)
    assert client.requested_offsets[0] == (partial_len // 4096) * 4096
    assert sleeps == [3, 1]  # FloodWait (2+1s) and first exponential backoff (1s)
    assert hashlib.sha256(part_file.read_bytes()).hexdigest() == hashlib.sha256(full_data).hexdigest()


async def test_download_interrupt_and_resume_continuity(tmp_path: Path) -> None:
    full_data = bytes((i * 19 + 7) % 256 for i in range(260_000))
    part_file = tmp_path / "resume_me.mp4.part"
    part_file.write_bytes(full_data[:5_000])

    src = TelegramSource(chat="demo_chan", message_id=55)
    client1 = FakeDownloaderClient(
        full_data,
        message=_make_sample_message(len(full_data), "resume_me.mp4"),
        stream_script=[{"fail_at_chunk": 1, "error": KeyboardInterrupt()}],
    )
    remote = await fetch_remote_media(client1, src)
    plan1 = build_download_plan(analyze_local_file(part_file), remote)

    res1 = await download_missing_bytes(
        client1,
        remote,
        plan1,
        chunk_size=65_536,
        connections=1,
        show_progress=False,
    )
    assert res1.interrupted is True
    assert res1.completed is False
    mid_size = part_file.stat().st_size
    assert mid_size > 5_000
    assert mid_size < len(full_data)
    assert part_file.read_bytes() == full_data[:mid_size]

    # Resume a second time from whatever was flushed to disk
    client2 = FakeDownloaderClient(full_data, message=_make_sample_message(len(full_data), "resume_me.mp4"))
    plan2 = build_download_plan(analyze_local_file(part_file), remote)
    res2 = await download_missing_bytes(
        client2,
        remote,
        plan2,
        chunk_size=65_536,
        connections=1,
        show_progress=False,
    )
    assert res2.completed is True
    assert res2.final_size == len(full_data)
    assert part_file.read_bytes() == full_data


async def test_download_sliding_window_out_of_order_blocks(tmp_path: Path) -> None:
    full_data = bytes((i * 53 + 3) % 256 for i in range(320_000))
    partial_len = 10_000  # aligned_offset = 8192, skip = 1808
    part_file = tmp_path / "parallel.mp4.part"
    part_file.write_bytes(full_data[:partial_len])

    # Deliberately delay earlier blocks longer than later blocks to test strict sequential assembly
    delays = {
        8192: 0.04,
        8192 + 65536: 0.02,
        8192 + 2 * 65536: 0.0,
    }
    src = TelegramSource(chat="demo_chan", message_id=99)
    client = FakeDownloaderClient(
        full_data,
        message=_make_sample_message(len(full_data), "parallel.mp4"),
        delay_by_offset=delays,
    )
    remote = await fetch_remote_media(client, src)
    plan = build_download_plan(analyze_local_file(part_file), remote)

    result = await download_missing_bytes(
        client,
        remote,
        plan,
        chunk_size=65_536,
        connections=3,
        show_progress=False,
    )

    assert result.completed is True
    assert result.final_size == len(full_data)
    assert hashlib.sha256(part_file.read_bytes()).hexdigest() == hashlib.sha256(full_data).hexdigest()
