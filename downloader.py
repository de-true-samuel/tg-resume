"""Telegram link/source resolution and interrupt-safe byte-range video downloader."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from telethon.errors import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    FloodWaitError,
    RPCError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo
from tqdm import tqdm

from models import (
    DEFAULT_CHUNK_SIZE,
    DownloadPlan,
    DownloadResult,
    MTPROTO_OFFSET_ALIGN,
    RemoteMediaError,
    RemoteMediaInfo,
    SourceParseError,
    TelegramSource,
    VALID_CHUNK_SIZES,
)

logger = logging.getLogger("tg_resume.downloader")

_PRIVATE_LINK_RE = re.compile(r"^/c/(?P<channel>\d+)/(?:(?P<topic>\d+)/)?(?P<msg>\d+)/?$")
_PUBLIC_LINK_RE = re.compile(r"^/(?P<username>[A-Za-z0-9_]{3,})/(?:(?P<topic>\d+)/)?(?P<msg>\d+)/?$")

_MAX_TRANSIENT_RETRIES = 5
_FSYNC_INTERVAL_BYTES = 4 * 1024 * 1024  # Flush to OS every 4 MiB


def parse_telegram_source(
    link: str | None = None,
    chat: str | int | None = None,
    message_id: int | None = None,
) -> TelegramSource:
    """Parse a Telegram message URL or explicit chat + message_id reference."""
    if link is not None and link.strip():
        raw = link.strip()
        normalized = raw if "://" in raw else f"https://{raw}"
        parsed = urlparse(normalized)
        host = (parsed.netloc or "").lower()
        if host not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}:
            raise SourceParseError(f"Unsupported Telegram link host '{parsed.netloc}' in '{raw}'.")

        path = parsed.path or ""
        priv_match = _PRIVATE_LINK_RE.match(path)
        if priv_match:
            channel_id = int(f"-100{priv_match.group('channel')}")
            topic_raw = priv_match.group("topic")
            msg_id = int(priv_match.group("msg"))
            return TelegramSource(
                chat=channel_id,
                message_id=msg_id,
                topic_id=int(topic_raw) if topic_raw else None,
                raw_input=raw,
            )

        pub_match = _PUBLIC_LINK_RE.match(path)
        if pub_match:
            username = pub_match.group("username")
            if username.lower() in {"c", "s", "joinchat", "addstickers"}:
                raise SourceParseError(f"Link '{raw}' does not point to a specific Telegram message.")
            topic_raw = pub_match.group("topic")
            msg_id = int(pub_match.group("msg"))
            return TelegramSource(
                chat=username,
                message_id=msg_id,
                topic_id=int(topic_raw) if topic_raw else None,
                raw_input=raw,
            )

        raise SourceParseError(
            f"Could not parse Telegram message link '{raw}'. "
            "Expected format like https://t.me/c/1234567890/123 or https://t.me/channel/123."
        )

    if chat is None or str(chat).strip() == "":
        raise SourceParseError("Provide either a Telegram message link or both chat and message ID.")
    if message_id is None or message_id <= 0:
        raise SourceParseError("A positive integer message ID is required when specifying a chat.")

    if isinstance(chat, int):
        resolved_chat: int | str = chat
    else:
        chat_str = chat.strip()
        try:
            resolved_chat = int(chat_str)
        except ValueError:
            resolved_chat = chat_str.lstrip("@")
            if not resolved_chat:
                raise SourceParseError("Chat username cannot be empty.")

    return TelegramSource(
        chat=resolved_chat,
        message_id=message_id,
        raw_input=f"{resolved_chat}:{message_id}",
    )


def _extract_document_metadata(
    msg: Any,
    source: TelegramSource,
) -> RemoteMediaInfo:
    document = getattr(msg, "document", None)
    if document is None:
        media = getattr(msg, "media", None)
        document = getattr(media, "document", None) if media is not None else None

    if document is None:
        raise RemoteMediaError(
            f"Message {source.message_id} in '{source.chat}' does not contain a downloadable video or document."
        )

    mime_type = getattr(document, "mime_type", None) or "application/octet-stream"
    total_size = int(getattr(document, "size", 0) or 0)
    if total_size <= 0:
        raise RemoteMediaError(f"Telegram reported an invalid file size ({total_size}) for message {source.message_id}.")

    file_name: str | None = None
    duration_sec: float | None = None
    width: int | None = None
    height: int | None = None

    for attr in getattr(document, "attributes", []) or []:
        if isinstance(attr, DocumentAttributeFilename) or hasattr(attr, "file_name"):
            candidate = getattr(attr, "file_name", None)
            if candidate:
                file_name = str(candidate)
        if isinstance(attr, DocumentAttributeVideo) or (
            hasattr(attr, "duration") and hasattr(attr, "w") and hasattr(attr, "h")
        ):
            dur = getattr(attr, "duration", None)
            duration_sec = float(dur) if dur is not None else duration_sec
            width = getattr(attr, "w", width)
            height = getattr(attr, "h", height)

    if not file_name:
        ext = ".mkv" if "matroska" in mime_type else ".mp4"
        file_name = f"telegram_{source.message_id}{ext}"

    dc_id = int(getattr(document, "dc_id", 0) or 0)
    media_handle = getattr(msg, "media", None) or document

    return RemoteMediaInfo(
        file_name=file_name,
        total_size=total_size,
        mime_type=mime_type,
        duration_sec=duration_sec,
        width=width,
        height=height,
        dc_id=dc_id,
        message_ref=source,
        media_handle=media_handle,
    )


async def fetch_remote_media(
    client: Any,
    source: TelegramSource,
) -> RemoteMediaInfo:
    """Resolve the Telegram chat/message and extract video metadata."""
    try:
        entity = await client.get_input_entity(source.chat)
        msg = await client.get_messages(entity, ids=source.message_id)
    except (ChannelPrivateError, ChatAdminRequiredError) as exc:
        raise RemoteMediaError(
            f"Access denied to Telegram chat '{source.chat}'. Ensure your account has access."
        ) from exc
    except (UsernameInvalidError, UsernameNotOccupiedError, ValueError) as exc:
        raise RemoteMediaError(f"Telegram chat '{source.chat}' could not be found: {exc}") from exc
    except FloodWaitError as exc:
        raise RemoteMediaError(
            f"Telegram rate-limited metadata lookup. Please wait {exc.seconds} seconds."
        ) from exc
    except RPCError as exc:
        raise RemoteMediaError(f"Telegram RPC error fetching message {source.message_id}: {exc}") from exc

    if isinstance(msg, list):
        msg = msg[0] if msg else None
    if msg is None:
        raise RemoteMediaError(
            f"Message {source.message_id} was not found in '{source.chat}' (deleted or inaccessible)."
        )

    return _extract_document_metadata(msg, source)


def _trim_leading_bytes(chunk: bytes | memoryview, skip_remaining: int) -> tuple[bytes, int]:
    raw = bytes(chunk)
    if skip_remaining <= 0:
        return raw, 0
    if len(raw) <= skip_remaining:
        return b"", skip_remaining - len(raw)
    return raw[skip_remaining:], 0


def _flush_and_sync(fh: Any) -> None:
    fh.flush()
    try:
        os.fsync(fh.fileno())
    except OSError:
        # Some virtual/mock file descriptors do not support fsync
        pass


async def _close_stream(stream: Any) -> None:
    close_fn = getattr(stream, "aclose", None) or getattr(stream, "close", None)
    if close_fn is not None:
        res = close_fn()
        if asyncio.iscoroutine(res):
            await res


async def _download_sequential(
    client: Any,
    media_handle: Any,
    plan: DownloadPlan,
    fh: Any,
    pbar: tqdm,
    chunk_size: int,
    sleep_fn: Callable[[float], Any],
) -> int:
    """Stream remaining bytes sequentially with automatic FloodWait and transient retry."""
    current_pos = plan.start_offset
    bytes_written = 0
    since_sync = 0
    transient_failures = 0

    while current_pos < plan.total_size:
        aligned = (current_pos // MTPROTO_OFFSET_ALIGN) * MTPROTO_OFFSET_ALIGN
        skip_remaining = current_pos - aligned

        stream = client.iter_download(
            media_handle,
            offset=aligned,
            request_size=chunk_size,
            chunk_size=chunk_size,
            file_size=plan.total_size,
        )
        try:
            async for raw_chunk in stream:
                transient_failures = 0
                payload, skip_remaining = _trim_leading_bytes(raw_chunk, skip_remaining)
                if not payload:
                    continue

                max_needed = plan.total_size - current_pos
                if len(payload) > max_needed:
                    payload = payload[:max_needed]

                fh.write(payload)
                written_now = len(payload)
                current_pos += written_now
                bytes_written += written_now
                since_sync += written_now
                pbar.update(written_now)

                if since_sync >= _FSYNC_INTERVAL_BYTES:
                    _flush_and_sync(fh)
                    since_sync = 0

                if current_pos >= plan.total_size:
                    break
            else:
                if current_pos < plan.total_size:
                    raise RemoteMediaError(
                        f"Telegram stream ended unexpectedly at {current_pos}/{plan.total_size} bytes."
                    )
        except FloodWaitError as exc:
            wait_sec = max(1, int(exc.seconds)) + 1
            logger.warning("FloodWaitError: pausing download for %ds at offset %d", wait_sec, current_pos)
            pbar.set_postfix_str(f"FloodWait {wait_sec}s")
            _flush_and_sync(fh)
            since_sync = 0
            await sleep_fn(wait_sec)
            pbar.set_postfix_str("")
        except (OSError, asyncio.TimeoutError) as exc:
            transient_failures += 1
            if transient_failures > _MAX_TRANSIENT_RETRIES:
                raise RemoteMediaError(
                    f"Download failed after {_MAX_TRANSIENT_RETRIES} network retries at offset {current_pos}: {exc}"
                ) from exc
            backoff = 2 ** (transient_failures - 1)
            logger.warning(
                "Network error (%s); retrying (%d/%d) in %ds at offset %d",
                exc,
                transient_failures,
                _MAX_TRANSIENT_RETRIES,
                backoff,
                current_pos,
            )
            pbar.set_postfix_str(f"Retry {transient_failures}/{_MAX_TRANSIENT_RETRIES}")
            _flush_and_sync(fh)
            since_sync = 0
            await sleep_fn(backoff)
            pbar.set_postfix_str("")
        finally:
            await _close_stream(stream)

    return bytes_written


async def _fetch_single_block(
    client: Any,
    media_handle: Any,
    block_offset: int,
    expected_len: int,
    total_size: int,
    chunk_size: int,
    pbar: tqdm,
    sleep_fn: Callable[[float], Any],
) -> bytes:
    """Fetch one contiguous block with per-block FloodWait and transient retry."""
    transient_failures = 0
    while True:
        buf = bytearray()
        stream = client.iter_download(
            media_handle,
            offset=block_offset,
            request_size=chunk_size,
            chunk_size=chunk_size,
            file_size=total_size,
        )
        try:
            async for raw_chunk in stream:
                buf.extend(bytes(raw_chunk))
                if len(buf) >= expected_len:
                    return bytes(buf[:expected_len])
            if len(buf) >= expected_len:
                return bytes(buf[:expected_len])
            raise RemoteMediaError(
                f"Block at offset {block_offset} ended early ({len(buf)}/{expected_len} bytes)."
            )
        except FloodWaitError as exc:
            wait_sec = max(1, int(exc.seconds)) + 1
            pbar.set_postfix_str(f"FloodWait {wait_sec}s")
            await sleep_fn(wait_sec)
            pbar.set_postfix_str("")
        except (OSError, asyncio.TimeoutError) as exc:
            transient_failures += 1
            if transient_failures > _MAX_TRANSIENT_RETRIES:
                raise RemoteMediaError(
                    f"Block download at offset {block_offset} failed after {_MAX_TRANSIENT_RETRIES} retries: {exc}"
                ) from exc
            backoff = 2 ** (transient_failures - 1)
            pbar.set_postfix_str(f"Retry {transient_failures}/{_MAX_TRANSIENT_RETRIES}")
            await sleep_fn(backoff)
            pbar.set_postfix_str("")
        finally:
            await _close_stream(stream)


async def _download_sliding_window(
    client: Any,
    media_handle: Any,
    plan: DownloadPlan,
    fh: Any,
    pbar: tqdm,
    chunk_size: int,
    connections: int,
    sleep_fn: Callable[[float], Any],
) -> int:
    """Download blocks concurrently while writing strictly in sequential offset order."""
    blocks: list[tuple[int, int]] = []
    pos = plan.aligned_offset
    while pos < plan.total_size:
        block_len = min(chunk_size, plan.total_size - pos)
        blocks.append((pos, block_len))
        pos += block_len

    total_blocks = len(blocks)
    window_limit = connections * 4
    ready_buffer: dict[int, bytes] = {}
    next_to_schedule = 0
    next_to_write = 0
    condition = asyncio.Condition()
    worker_error: BaseException | None = None
    bytes_written = 0
    since_sync = 0

    async def worker() -> None:
        nonlocal next_to_schedule, worker_error
        while True:
            async with condition:
                while (
                    worker_error is None
                    and next_to_schedule < total_blocks
                    and (next_to_schedule - next_to_write) >= window_limit
                ):
                    await condition.wait()

                if worker_error is not None or next_to_schedule >= total_blocks:
                    return

                block_idx = next_to_schedule
                next_to_schedule += 1

            block_offset, block_len = blocks[block_idx]
            try:
                data = await _fetch_single_block(
                    client,
                    media_handle,
                    block_offset,
                    block_len,
                    plan.total_size,
                    chunk_size,
                    pbar,
                    sleep_fn,
                )
            except BaseException as exc:
                async with condition:
                    if worker_error is None:
                        worker_error = exc
                    condition.notify_all()
                return

            async with condition:
                ready_buffer[block_idx] = data
                condition.notify_all()

    workers = [asyncio.create_task(worker()) for _ in range(connections)]
    skip_remaining = plan.skip_leading_bytes

    try:
        while next_to_write < total_blocks:
            async with condition:
                while next_to_write not in ready_buffer and worker_error is None:
                    await condition.wait()

                if next_to_write in ready_buffer:
                    block_data = ready_buffer.pop(next_to_write)
                    next_to_write += 1
                    condition.notify_all()
                elif worker_error is not None:
                    raise worker_error
                else:
                    continue

            payload, skip_remaining = _trim_leading_bytes(block_data, skip_remaining)
            if payload:
                fh.write(payload)
                written_now = len(payload)
                bytes_written += written_now
                since_sync += written_now
                pbar.update(written_now)

                if since_sync >= _FSYNC_INTERVAL_BYTES:
                    _flush_and_sync(fh)
                    since_sync = 0

        await asyncio.gather(*workers)
        return bytes_written
    finally:
        for task in workers:
            if not task.done():
                task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


async def download_missing_bytes(
    client: Any,
    media: RemoteMediaInfo,
    plan: DownloadPlan,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    connections: int = 1,
    *,
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
    show_progress: bool = True,
) -> DownloadResult:
    """Stream only the missing byte range from Telegram and append safely to local_path."""
    if chunk_size not in VALID_CHUNK_SIZES:
        valid = ", ".join(str(size) for size in VALID_CHUNK_SIZES)
        raise ValueError(f"chunk_size must be one of: {valid}.")
    if not 1 <= connections <= 4:
        raise ValueError("connections must be between 1 and 4.")

    if plan.remaining_bytes == 0:
        return DownloadResult(
            file_path=plan.local_path,
            bytes_written=0,
            final_size=plan.start_offset,
            completed=True,
            interrupted=False,
        )

    media_handle = media.media_handle
    if media_handle is None:
        refreshed = await fetch_remote_media(client, media.message_ref)
        media_handle = refreshed.media_handle

    bytes_written = 0
    interrupted = False

    with plan.local_path.open("r+b") as fh:
        fh.seek(plan.start_offset)
        fh.truncate(plan.start_offset)

        pbar = tqdm(
            total=plan.total_size,
            initial=plan.start_offset,
            unit="B",
            unit_scale=True,
            unit_divisor=1024,
            desc=plan.final_path.name,
            disable=not show_progress,
        )
        try:
            if connections == 1:
                bytes_written = await _download_sequential(
                    client,
                    media_handle,
                    plan,
                    fh,
                    pbar,
                    chunk_size,
                    sleep_fn,
                )
            else:
                bytes_written = await _download_sliding_window(
                    client,
                    media_handle,
                    plan,
                    fh,
                    pbar,
                    chunk_size,
                    connections,
                    sleep_fn,
                )
        except (KeyboardInterrupt, asyncio.CancelledError):
            interrupted = True
            logger.info("Download interrupted; flushed %d newly downloaded bytes.", bytes_written)
        finally:
            _flush_and_sync(fh)
            pbar.close()

    final_size = plan.local_path.stat().st_size
    completed = (not interrupted) and (final_size == plan.total_size)
    return DownloadResult(
        file_path=plan.local_path,
        bytes_written=bytes_written,
        final_size=final_size,
        completed=completed,
        interrupted=interrupted,
    )
