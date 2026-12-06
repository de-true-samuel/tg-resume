# Implementation Plan — Telegram Partial Video Resumer & Completer

| Field | Value |
|-------|-------|
| **Project** | Telegram Partial Video Resumer & Completer |
| **Version** | 1.0 |
| **References** | [SPEC.md](file:///c:/Users/user/Documents/artifacts/tg-resume/SPEC.md), [TECHNICAL_DESIGN.md](file:///c:/Users/user/Documents/artifacts/tg-resume/TECHNICAL_DESIGN.md) |

---

## Overview

This plan breaks implementation into **6 sequential phases**. Each phase delivers a testable slice of functionality, starting from shared data contracts and moving outward through authentication, local inspection, byte-range downloading, FFmpeg finalization, and CLI orchestration.

```mermaid
flowchart LR
    P1["Phase 1<br/>Scaffolding & Models"] --> P2["Phase 2<br/>Auth (auth.py)"]
    P1 --> P3["Phase 3<br/>Detector (detector.py)"]
    P2 --> P4["Phase 4<br/>Downloader (downloader.py)"]
    P3 --> P4
    P3 --> P5["Phase 5<br/>Finisher (finisher.py)"]
    P4 --> P6["Phase 6<br/>CLI & E2E (main.py)"]
    P5 --> P6
```

---

## Phase 1: Project Scaffolding & Core Contracts

**Goal:** Establish the Python project layout, dependencies, shared data models, and exception hierarchy so all modules compile against stable interfaces.

### Tasks
1. Create project configuration and dependency manifests:
   - `pyproject.toml` (Python `>=3.10`, script entry point `tg-resume = main:cli_entry`, `pytest` dev dependency).
   - `requirements.txt` (`telethon`, `tqdm`, `rich`, `python-dotenv`).
   - `.gitignore` (exclude `.session*`, `.env`, `__pycache__/`, `*.part`, `*.mp4`, `*.mkv`, logs).
   - `.env.example` documenting `TG_API_ID` and `TG_API_HASH`.
2. Implement `models.py`:
   - Dataclasses: `AppConfig`, `TelegramSource`, `RemoteMediaInfo`, `LocalFileAnalysis`, `DownloadPlan`, `DownloadResult`, `FinishResult`.
   - Exception hierarchy rooted at `ResumeError` (`ConfigError`, `AuthError`, `LocalFileError`, `InsufficientSpaceError`, `SourceParseError`, `RemoteMediaError`, `SizeMismatchError`, `DownloadInterruptedError`, `FinalizeError`).
3. Add shared helper utilities (e.g., byte formatting `format_bytes()` and logging setup).

### Deliverables & Exit Criteria
- Clean project directory with installable dependencies.
- Unit tests verifying dataclass construction, immutability, and exception inheritance pass via `pytest`.

---

## Phase 2: Telegram Authentication & Session Management (`auth.py`)

**Goal:** Enable one-time Telegram login with persistent local session storage so subsequent runs connect automatically.

### Tasks
1. Implement credential resolution:
   - Read from CLI/config, environment variables (`TG_API_ID`, `TG_API_HASH`), local `.env`, or `~/.tg-resume/.env`, with interactive fallback prompt.
   - Validate integer `api_id` and non-empty `api_hash`, raising `ConfigError` on invalid input.
2. Implement `TelegramAuthManager`:
   - Async context manager (`__aenter__` / `__aexit__`) creating the session directory (`~/.tg-resume/`) and connecting `TelegramClient`.
   - Check `is_user_authorized()`; if unauthorized, run interactive phone + OTP + optional 2FA (`SessionPasswordNeededError`) flow.
   - Map Telethon auth failures (`PhoneCodeInvalidError`, `PasswordHashInvalidError`, `FloodWaitError`) into `AuthError`.

### Deliverables & Exit Criteria
- `auth.py` completed and documented.
- Unit tests with mocked `TelegramClient` covering: already-authorized session, first-time OTP login, 2FA password prompt, invalid OTP error handling, and clean disconnect on exit.

---

## Phase 3: Local File Analysis & Download Planning (`detector.py`)

**Goal:** Accurately inspect partial local files, guard against file locks and disk exhaustion, and compute exact 4096-byte-aligned resume plans (`FR1`, `FR2`, `FR5`, `FR12`).

### Tasks
1. Implement `analyze_local_file()`:
   - Validate file existence, regular-file check, and read/write lock check (`"r+b"` open test).
   - Capture exact byte size via `Path.stat().st_size` and `.part`/`.partial`/`.tmp` flag.
2. Implement optional `ffprobe` inspection (`probe_frames=True`, `FR12`):
   - Execute `ffprobe` to extract last valid packet `pts_time` and byte end position.
   - Gracefully handle missing `ffprobe` or non-faststart MP4 files lacking a leading `moov` atom (`probe_error` message without aborting).
3. Implement `check_disk_space()`:
   - Calculate required bytes (`remaining_bytes` + `total_size + 10 MiB` when remuxing) vs `shutil.disk_usage().free`.
4. Implement `build_download_plan()`:
   - Enforce `current_size <= total_size` (raise `SizeMismatchError` if local file is larger).
   - Compute `aligned_offset = (start_offset // 4096) * 4096` and `skip_leading_bytes`.
   - Derive `final_path` from `--output`, `.part` stripping, or `remote.file_name` extension.

### Deliverables & Exit Criteria
- `detector.py` completed.
- Unit tests covering: exact byte detection, unaligned file offsets (e.g., `10000` bytes -> `aligned_offset=8192`, `skip=1808`), local-larger-than-remote rejection, `.part` filename stripping, insufficient disk space errors, and mocked `ffprobe` parsing.

---

## Phase 4: Telegram Link Parsing & Byte-Range Downloader (`downloader.py`)

**Goal:** Resolve Telegram video metadata and stream only missing bytes with real-time progress, `FloodWait` recovery, optional multi-connection speedups, and interrupt-safe resume (`FR3`, `FR4`, `FR6`, `FR7`, `FR10`, `FR11`).

### Tasks
1. Implement `parse_telegram_source()`:
   - Support `https://t.me/c/<id>/<msg_id>`, `https://t.me/c/<id>/<topic>/<msg_id>`, `https://t.me/<username>/<msg_id>`, topic links, and direct `chat` + `message_id`.
   - Strip query parameters and raise `SourceParseError` on malformed references.
2. Implement `fetch_remote_media()`:
   - Resolve entity and message, validate that downloadable document/video media is attached, and populate `RemoteMediaInfo` (64-bit `total_size`, `file_name`, `mime_type`, duration/resolution).
3. Implement sequential byte-range streaming (`connections == 1`):
   - Stream via `client.iter_download(..., offset=plan.aligned_offset, request_size=chunk_size)`.
   - Open file in `"r+b"`, `seek(plan.start_offset)`, `truncate(plan.start_offset)`, discard `skip_leading_bytes`, and append chunks with `tqdm` progress (`%`, speed, ETA).
4. Implement sliding-window multi-connection downloader (`connections > 1`):
   - Partition remaining bytes into ordered chunks fetched concurrently by bounded worker tasks.
   - Commit chunks sequentially via a single writer coroutine so the file on disk remains a strict contiguous prefix at all times.
5. Implement resilience & pause/resume:
   - Automatic `FloodWaitError` sleep + retry with status update.
   - Exponential backoff on transient socket/timeout drops.
   - `SIGINT` / `CancelledError` handling that flushes + `os.fsync()`s before returning `DownloadResult(interrupted=True)`.

### Deliverables & Exit Criteria
- `downloader.py` completed.
- Unit tests with fake async byte streams verifying: all link formats, unaligned offset byte trimming (verifying exact SHA-256 match against full reference file after multi-step resume), multi-connection ordered assembly, `FloodWaitError` retry, and clean interruption/resume across two runs.

---

## Phase 5: Video Finalization, Remuxing & Verification (`finisher.py`)

**Goal:** Verify byte completeness, remux the container losslessly with FFmpeg for full seekability/playback, and atomically commit the finished video (`FR8`, `FR9`).

### Tasks
1. Implement pre-remux size check (`actual_size == remote.total_size`).
2. Implement FFmpeg/ffprobe binary discovery (`shutil.which`) with safe fallback warning if FFmpeg is not installed.
3. Implement container-aware remuxing to a same-directory temp file:
   - MP4/MOV/M4V: `ffmpeg -y -v error -i <in> -c copy -movflags +faststart <temp>`
   - MKV/WebM/other: `ffmpeg -y -v error -i <in> -c copy <temp>`
4. Implement post-remux `ffprobe` stream & duration verification (`duration > 0`, video/audio stream present).
5. Implement atomic `os.replace(temp_out, target_path)`, optional `--keep-backup` handling, and `.part`/temp cleanup on success (and temp-only cleanup on failure so the raw download is never lost).

### Deliverables & Exit Criteria
- `finisher.py` completed.
- Integration test (skipped gracefully if `ffmpeg` is absent in test environment, otherwise run) generating a synthetic video, simulating a `.part` completion, remuxing, and asserting valid output size and playable duration via `ffprobe`.

---

## Phase 6: CLI Interface, Orchestration & Documentation (`main.py`)

**Goal:** Tie all modules together into an intuitive cross-platform CLI with interactive prompts, clear diagnostics, and end-to-end verification.

### Tasks
1. Implement `argparse` CLI flags (`-f`, `-l`, `-c`, `-m`, `-o`, `--connections`, `--chunk-size`, `--no-remux`, `--probe`, `--keep-backup`, `--session`, `--log`) and interactive prompts when required inputs are omitted.
2. Implement `async_main()` orchestrating `parse_telegram_source` -> `analyze_local_file` -> `TelegramAuthManager` -> `fetch_remote_media` -> `build_download_plan` -> `check_disk_space` -> `download_missing_bytes` -> `finalize_video`.
3. Add `rich` summary tables/status panels (with clean plain-text fallback), `KeyboardInterrupt` wrapper for Windows & POSIX compatibility, and standardized exit codes (`0`–`5`).
4. Write `README.md` covering prerequisites (Python 3.10+, FFmpeg, Telegram `api_id`/`api_hash`), installation, usage examples, and troubleshooting.
5. Run full test suite (`pytest`) and manual/CLI smoke tests (`tg-resume --help`, invalid link handling, end-to-end mocked partial-to-complete pipeline).

### Deliverables & Exit Criteria
- Complete, runnable `tg-resume` CLI tool across Windows, Linux, and macOS.
- All unit and integration tests passing with zero unhandled tracebacks on expected error paths.
- Updated `README.md` ready for end users.
