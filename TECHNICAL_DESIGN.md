# Detailed Technical Design — Telegram Partial Video Resumer & Completer

| Field | Value |
|-------|-------|
| **Project** | Telegram Partial Video Resumer & Completer |
| **Version** | 1.0 |
| **Based On** | [SPEC.md](file:///c:/Users/user/Documents/artifacts/tg-resume/SPEC.md) |
| **Target Runtime** | Python 3.10+ (Windows, Linux, macOS) |

---

## 1. System Architecture & Module Dependency Graph

The codebase is organized as a clean, layered pipeline orchestrated by `main.py`, with shared data structures and custom exceptions isolated in `models.py` (or defined cleanly as shared contracts) so modules remain decoupled and testable.

```mermaid
flowchart LR
    MAIN["main.py<br/>(CLI, Config, Orchestration)"] --> AUTH["auth.py<br/>(Session & Login)"]
    MAIN --> DET["detector.py<br/>(Local File & ffprobe)"]
    MAIN --> DL["downloader.py<br/>(Link Parse & Range Stream)"]
    MAIN --> FIN["finisher.py<br/>(Verify & FFmpeg Remux)"]

    AUTH --> MOD["models.py<br/>(Dataclasses & Errors)"]
    DET --> MOD
    DL --> MOD
    FIN --> MOD
```

### External Dependencies
| Package / Binary | Purpose | Version / Notes |
|------------------|---------|-----------------|
| `telethon` | MTProto client, `upload.getFile` offset streaming | `>=1.36` |
| `tqdm` | Real-time transfer progress bar (%, speed, ETA) | `>=4.66` |
| `rich` *(optional)* | Structured terminal panels, tables, and prompt styling | `>=13.7` |
| `python-dotenv` *(optional)* | Loading `TG_API_ID` / `TG_API_HASH` from `.env` | `>=1.0` |
| `ffmpeg` & `ffprobe` | System binaries for container remuxing and probing | System `PATH` |

---

## 2. Shared Data Contracts & Error Hierarchy (`models.py`)

Defining immutable/structured dataclasses prevents passing raw dicts between modules.

### 2.1 Data Models

```python
@dataclass(frozen=True)
class AppConfig:
    api_id: int
    api_hash: str
    session_path: Path
    chunk_size: int = 524_288          # 512 KiB (MTProto-safe max chunk size)
    connections: int = 1               # 1 = sequential; >1 = sliding-window parallel workers
    remux: bool = True
    probe_frames: bool = False
    keep_raw_backup: bool = False
    log_file: Path | None = None

@dataclass(frozen=True)
class TelegramSource:
    chat: int | str                    # Channel/supergroup ID (e.g. -100123...) or @username
    message_id: int
    topic_id: int | None = None        # Optional forum topic ID from link
    raw_input: str = ""

@dataclass(frozen=True)
class RemoteMediaInfo:
    file_name: str
    total_size: int                    # int64 byte count from Telegram Document
    mime_type: str
    duration_sec: float | None
    width: int | None
    height: int | None
    dc_id: int
    message_ref: TelegramSource

@dataclass(frozen=True)
class LocalFileAnalysis:
    path: Path
    current_size: int                  # Exact bytes currently on disk
    is_part_file: bool
    last_valid_pts: float | None = None
    last_valid_byte_end: int | None = None
    probe_error: str | None = None

@dataclass(frozen=True)
class DownloadPlan:
    local_path: Path
    final_path: Path
    start_offset: int                  # Exact byte offset where appending begins
    aligned_offset: int                # 4096-aligned offset passed to MTProto
    skip_leading_bytes: int            # aligned_offset -> start_offset overlap to discard
    total_size: int
    remaining_bytes: int

@dataclass(frozen=True)
class DownloadResult:
    file_path: Path
    bytes_written: int
    final_size: int
    completed: bool
    interrupted: bool

@dataclass(frozen=True)
class FinishResult:
    output_path: Path
    final_size: int
    remuxed: bool
    verified_duration_sec: float | None
```

### 2.2 Exception Hierarchy

```text
ResumeError (base)
├── ConfigError               # Missing/invalid API credentials or CLI options
├── AuthError                 # Failed login, invalid phone/code/2FA, revoked session
├── LocalFileError            # Missing file, permission denied, directory passed
├── InsufficientSpaceError    # Free disk space < required bytes
├── SourceParseError          # Unrecognized Telegram link or chat/message format
├── RemoteMediaError          # Message missing, access denied, or contains no video
├── SizeMismatchError         # Local file > remote size, or post-download mismatch
├── DownloadInterruptedError  # Clean pause (SIGINT / network drop) after flushing disk
└── FinalizeError             # FFmpeg failure or post-remux verification failure
```

---

## 3. Module Design: `auth.py`

### 3.1 Responsibility
Manage Telegram API credentials (`api_id`, `api_hash`), persistent Telethon `.session` lifecycle, first-time interactive authentication (including 2FA), and clean connection teardown.

### 3.2 Credential & Session Storage Strategy
- **Credential resolution order**:
  1. Explicit CLI flags / environment variables (`TG_API_ID`, `TG_API_HASH`).
  2. Local `.env` file in working directory or `~/.tg-resume/.env`.
  3. Interactive prompt on first run (optionally saved to `~/.tg-resume/.env` with `0600` permissions on POSIX).
- **Session file path**:
  - Default: `Path.home() / ".tg-resume" / "tg_resume.session"` (overridable via `--session`).
  - Directory created automatically with `mkdir(parents=True, exist_ok=True)`.

### 3.3 Public Interface

```python
class TelegramAuthManager:
    def __init__(self, api_id: int, api_hash: str, session_path: Path) -> None: ...
    async def connect(self) -> TelegramClient: ...
    async def disconnect(self) -> None: ...
    async def __aenter__(self) -> TelegramClient: ...
    async def __aexit__(self, exc_type, exc, tb) -> None: ...
```

### 3.4 Internal Flow
1. Instantiate `TelegramClient(str(self.session_path), self.api_id, self.api_hash)`.
2. Call `await client.connect()`.
3. Check `if not await client.is_user_authorized()`:
   - Prompt for phone number (`+countrycode...`).
   - Call `await client.send_code_request(phone)`.
   - Prompt for OTP code and call `await client.sign_in(phone=phone, code=code)`.
   - Catch `SessionPasswordNeededError` -> prompt with `getpass.getpass("2FA Password: ")` and call `await client.sign_in(password=password)`.
   - Catch `PhoneCodeInvalidError`, `PasswordHashInvalidError`, `FloodWaitError` and raise `AuthError` with actionable user messages.
4. Return the authorized `TelegramClient` instance.

---

## 4. Module Design: `detector.py`

### 4.1 Responsibility
Inspect the local partial file, measure exact byte progress, verify filesystem permissions and free disk space, and optionally run `ffprobe` (`FR12`) to detect the last valid video frame/timestamp.

### 4.2 Public Interface

```python
def analyze_local_file(
    file_path: Path,
    probe_frames: bool = False,
) -> LocalFileAnalysis: ...

def check_disk_space(
    target_dir: Path,
    remaining_bytes: int,
    total_size: int,
    will_remux: bool,
) -> tuple[int, int]:
    """Returns (required_bytes, available_bytes); raises InsufficientSpaceError if short."""

def build_download_plan(
    analysis: LocalFileAnalysis,
    remote: RemoteMediaInfo,
    output_override: Path | None = None,
    chunk_align: int = 4096,
) -> DownloadPlan: ...
```

### 4.3 Detailed Logic

#### A. File Validation & Size Detection
1. Resolve `file_path = file_path.expanduser().resolve()`.
2. Verify `file_path.exists()` and `file_path.is_file()`; otherwise raise `LocalFileError`.
3. Verify read + write access by attempting `open(file_path, "r+b")` briefly (catches Windows file locks by media players or Telegram Desktop before starting).
4. Read `current_size = file_path.stat().st_size`.
5. Detect `is_part_file = file_path.suffix.lower() in {".part", ".partial", ".tmp"}`.

#### B. Optional Advanced Frame/Timestamp Detection (`FR12`)
When `probe_frames=True` and `shutil.which("ffprobe")` is available:
1. Invoke:
   ```text
   ffprobe -v error -select_streams v:0 -show_entries packet=pts_time,pos,size -of json <file_path>
   ```
   *(Timeout guarded; parsed incrementally or via JSON output).*
2. Extract the final valid packet's `pts_time` and byte end (`int(pos) + int(size)`).
3. **Important Container Caveat**:
   - For `.mkv`, `.webm`, and `+faststart` `.mp4` (where `moov` atom is at the start of the file), `ffprobe` can read partial frames cleanly.
   - For standard non-faststart `.mp4` (where `moov` atom is written at the very end of the file), `ffprobe` will report `"moov atom not found"`. `detector.py` catches this gracefully, sets `probe_error="Container index (moov atom) not yet downloaded; falling back to byte-size resume."`, and continues without failing.

#### C. Disk Space Calculation
- Required space = `remaining_bytes`
- If `will_remux` is `True`: add `total_size + 10_485_760` (10 MiB safety margin) because `finisher.py` writes a temporary remuxed file before atomically replacing the completed download.
- Compare against `shutil.disk_usage(target_dir).free`. Raise `InsufficientSpaceError` with human-readable sizes if insufficient.

#### D. Download Plan & Alignment Calculation
1. Check `analysis.current_size` vs `remote.total_size`:
   - If `current_size > remote.total_size`: raise `SizeMismatchError` (warn user that local file exceeds Telegram's size; do not truncate automatically without explicit user choice).
   - If `current_size == remote.total_size`: `remaining_bytes = 0` (downloader skips transfer; pipeline moves to `finisher.py`).
2. Compute MTProto alignment (`4096` bytes):
   - `start_offset = analysis.current_size`
   - `aligned_offset = (start_offset // 4096) * 4096`
   - `skip_leading_bytes = start_offset - aligned_offset`
   - `remaining_bytes = remote.total_size - start_offset`
3. Determine `final_path`:
   - If `output_override` provided -> use `output_override`.
   - Else if `analysis.is_part_file` -> strip `.part`/`.tmp` suffix (e.g., `video.mp4.part` -> `video.mp4`; if no underlying video extension exists, derive extension from `remote.file_name` or `remote.mime_type`).
   - Else -> keep `analysis.path`.

---

## 5. Module Design: `downloader.py`

### 5.1 Responsibility
Parse Telegram message references, fetch remote media metadata, stream only the missing byte range starting at `aligned_offset`, handle MTProto chunk alignment and `FloodWaitError`, support multi-connection acceleration safely, and guarantee safe pause/resume on interruption.

### 5.2 Public Interface

```python
def parse_telegram_source(
    link: str | None = None,
    chat: str | None = None,
    message_id: int | None = None,
) -> TelegramSource: ...

async def fetch_remote_media(
    client: TelegramClient,
    source: TelegramSource,
) -> RemoteMediaInfo: ...

async def download_missing_bytes(
    client: TelegramClient,
    media: RemoteMediaInfo,
    plan: DownloadPlan,
    chunk_size: int = 524_288,
    connections: int = 1,
) -> DownloadResult: ...
```

### 5.3 Link & Source Parsing Rules (`parse_telegram_source`)
Supports all standard Telegram message reference formats:

| Input Format | Regex / Parsing Rule | Resolved `chat` | Resolved `message_id` |
|--------------|----------------------|-----------------|-----------------------|
| `https://t.me/c/1234567890/456` | Private channel/supergroup | `int(f"-100{1234567890}")` | `456` |
| `https://t.me/c/1234567890/12/456` | Private forum topic message | `int(f"-100{1234567890}")` | `456` (`topic_id=12`) |
| `https://t.me/mychannel/456` | Public channel/group | `"mychannel"` | `456` |
| `https://t.me/mychannel/12/456` | Public forum topic message | `"mychannel"` | `456` (`topic_id=12`) |
| Explicit `--chat` + `--msg-id` | Numeric string -> `int`, else `@username` | `int` or `str` | `msg_id` |

Strip query parameters (e.g., `?single`, `?comment=...`) before matching. Raise `SourceParseError` on invalid formats.

### 5.4 Remote Media Resolution (`fetch_remote_media`)
1. Resolve entity: `entity = await client.get_input_entity(source.chat)` (catches `ValueError`, `ChannelPrivateError`, `UsernameInvalidError` -> `RemoteMediaError`).
2. Fetch message: `msg = await client.get_messages(entity, ids=source.message_id)`.
3. Validate `msg` is not `None`, has `msg.media`, and `msg.document` (or `msg.video`) exists. Reject non-video/non-document messages (e.g., plain text, polls, photos) with `RemoteMediaError`.
4. Extract metadata:
   - `total_size = msg.document.size` (64-bit integer, supports 2 GB and 4 GB+ files).
   - `mime_type = msg.document.mime_type or "video/mp4"`.
   - `file_name`: from `DocumentAttributeFilename`, fallback to `f"telegram_{source.message_id}.mp4"`.
   - `duration_sec`, `width`, `height`: from `DocumentAttributeVideo` if present.
   - `dc_id = msg.document.dc_id`.

### 5.5 Byte-Range Streaming & Safe Append Engine

#### Core Alignment & Append Mechanism
Telethon's `client.iter_download(msg.media, offset=plan.aligned_offset, request_size=chunk_size, file_size=plan.total_size)` issues MTProto `upload.getFile` requests.

1. Validate `chunk_size`: must be a multiple of `4096` and divide `1_048_576` evenly (recommended default: `524_288` = 512 KiB; valid values: `65536`, `131072`, `262144`, `524288`).
2. Open `plan.local_path` in binary append mode (`"ab"`), or `"r+b"` seeked to `plan.start_offset`.
   - **Why `"r+b"` + `f.seek(plan.start_offset)` + `f.truncate(plan.start_offset)`**: Ensures the write position is strictly `start_offset` even if a user previously aborted mid-flush or truncated to a `ffprobe`-verified boundary.
3. Wrap `tqdm(total=plan.total_size, initial=plan.start_offset, unit="B", unit_scale=True, unit_divisor=1024)`.
4. For the first received chunk(s):
   - Maintain `to_skip = plan.skip_leading_bytes`.
   - While `to_skip > 0`, slice off `min(len(chunk), to_skip)` from the front of the incoming chunk and decrement `to_skip`.
5. Write remaining chunk bytes, call `f.flush()` periodically (e.g., every 4 MiB or on `finally`), and advance `pbar.update(len(written))`.

#### Multi-Connection Acceleration (`connections > 1`) — Contiguous Sliding-Window Design
To prevent out-of-order writes from leaving sparse holes in the file (which would corrupt `os.path.getsize`-based resume on interruption):
- **Partition** `[plan.aligned_offset, plan.total_size)` into sequential fixed-size block indices `0, 1, 2, ...` (e.g., 512 KiB each).
- **Worker pool** (`asyncio.Semaphore(connections)` / `connections` worker coroutines using pooled DC senders or `iter_download` with `offset` + `limit`): each worker downloads block `i` into an in-memory buffer and places `(i, data)` into a bounded dictionary (`window_size = connections * 4` max buffered blocks to cap RAM usage at ~8–16 MB).
- **Single Writer Coroutine**: Waits for `next_block_index` in strict sequential order `0, 1, 2, ...`, trims `skip_leading_bytes` on block `0`, appends contiguously to disk, frees buffer memory, and updates `tqdm`.
- **Result**: Even if interrupted at any instant (`Ctrl+C` or network failure), bytes `[0, disk_file_size)` are guaranteed 100% contiguous with zero holes.

#### Resilience: `FloodWaitError`, Retries, and Pause/Resume
- **FloodWait**: Catch `telethon.errors.FloodWaitError as e`: pause worker(s), update progress bar postfix (`f"FloodWait: sleeping {e.seconds}s"`), `await asyncio.sleep(e.seconds + 1)`, and retry the same offset.
- **Transient Network Errors** (`ConnectionError`, `TimeoutError`, `OSError` from socket): Exponential backoff retry (`2s`, `4s`, `8s`, up to 5 attempts) starting from the last uncommitted offset before failing cleanly.
- **Graceful Interruption (`SIGINT` / `asyncio.CancelledError`)**: Flush file handle, `os.fsync(f.fileno())`, close file cleanly, return `DownloadResult(..., completed=False, interrupted=True)` so `main.py` prints the exact bytes saved and how to resume.

---

## 6. Module Design: `finisher.py`

### 6.1 Responsibility
Verify downloaded byte size, rename `.part` files to the final target name, remux the container via FFmpeg (`-c copy`), verify playable streams via `ffprobe`, and clean up temporary files safely.

### 6.2 Public Interface

```python
def finalize_video(
    plan: DownloadPlan,
    remote: RemoteMediaInfo,
    remux: bool = True,
    keep_raw_backup: bool = False,
) -> FinishResult: ...
```

### 6.3 Detailed Finalization Pipeline

1. **Exact Size Verification (`FR8`)**:
   - Check `actual_size = plan.local_path.stat().st_size`.
   - If `actual_size != remote.total_size`: raise `SizeMismatchError(f"Expected {remote.total_size} bytes, got {actual_size} bytes")`.

2. **Target Path Resolution**:
   - Determine `target_path = plan.final_path`.
   - If `plan.local_path != target_path` (e.g. `.part` -> `.mp4`):
     - If `target_path` already exists, generate a non-destructive unique name or confirm overwrite before renaming.

3. **FFmpeg Availability Check**:
   - Check `ffmpeg_bin = shutil.which("ffmpeg")` and `ffprobe_bin = shutil.which("ffprobe")`.
   - If `remux=True` and `ffmpeg_bin is None`:
     - Rename `plan.local_path` to `target_path` (if `.part`), log a clear warning that FFmpeg is missing, and return `FinishResult(output_path=target_path, final_size=actual_size, remuxed=False, verified_duration_sec=None)`.

4. **Safe Container Remuxing (`FR9`)**:
   - Create temporary output path in the same directory so final swap is an atomic same-filesystem `os.replace`:
     `temp_out = target_path.with_name(f".{target_path.stem}.remuxing{target_path.suffix}")`
   - Select container-appropriate FFmpeg arguments:
     - **MP4 / MOV / M4V** (`.mp4`, `.mov`, `.m4v`):
       ```text
       ffmpeg -y -v error -i <source_path> -c copy -movflags +faststart <temp_out>
       ```
     - **MKV / WebM / Other** (`.mkv`, `.webm`, etc.):
       ```text
       ffmpeg -y -v error -i <source_path> -c copy <temp_out>
       ```
   - Execute via `subprocess.run(..., capture_output=True, text=True)`.
   - On non-zero exit code: remove `temp_out` (if created), preserve `<source_path>` untouched, and raise `FinalizeError` with FFmpeg's `stderr`.

5. **Post-Remux Verification (`ffprobe`)**:
   - Run:
     ```text
     ffprobe -v error -show_entries format=duration,size -show_streams -of json <temp_out>
     ```
   - Verify at least one valid video or audio stream exists and `duration` parses as `> 0`.
   - If verification fails, delete `temp_out`, keep `<source_path>` intact, and raise `FinalizeError`.

6. **Atomic Commit & Cleanup**:
   - If `keep_raw_backup=True` and `plan.local_path == target_path`: move raw file to `<stem>.raw<suffix>`.
   - Call `os.replace(temp_out, target_path)`.
   - If `plan.local_path != target_path` and `not keep_raw_backup` and `plan.local_path.exists()`: delete `plan.local_path` (the completed `.part` file).
   - Return `FinishResult`.

---

## 7. Module Design: `main.py`

### 7.1 Responsibility
Provide the CLI interface, interactive fallback prompts, logging setup, signal handling, and end-to-end execution of `auth` -> `detector` -> `downloader` -> `finisher`.

### 7.2 CLI Specification

```text
usage: tg-resume [-h] [-f FILE] [-l LINK] [-c CHAT] [-m MSG_ID] [-o OUTPUT]
                 [--connections N] [--chunk-size BYTES] [--no-remux]
                 [--probe] [--keep-backup] [--session PATH] [--log PATH]
```

| Flag | Description | Default |
|------|-------------|---------|
| `-f, --file` | Path to local partial video file | Prompt interactively |
| `-l, --link` | Telegram message URL (`https://t.me/...`) | Prompt if `--chat`/`--msg-id` omitted |
| `-c, --chat` | Telegram chat username or numeric ID | `None` |
| `-m, --msg-id` | Telegram message ID | `None` |
| `-o, --output` | Desired final output file path | Derived from `.part` / remote filename |
| `--connections` | Parallel download connections (`1`–`4`) | `1` |
| `--chunk-size` | MTProto chunk size in bytes (`65536`–`524288`) | `524288` |
| `--no-remux` | Skip FFmpeg remuxing step | `False` |
| `--probe` | Run `ffprobe` on local partial file before download (`FR12`) | `False` |
| `--keep-backup` | Keep un-remuxed raw file after remuxing | `False` |
| `--session` | Custom path to Telethon `.session` file | `~/.tg-resume/tg_resume.session` |
| `--log` | Write detailed debug/transfer logs to file | `None` |

### 7.3 Orchestration Sequence (`async_main`)

1. **Parse CLI & Load Config**: Build `AppConfig`; configure Python `logging` (console + optional `--log` file).
2. **Collect Inputs**: If `--file` or Telegram source is missing, prompt interactively via terminal UI.
3. **Validate Source Early**: Call `parse_telegram_source(...)` before connecting so malformed URLs fail immediately.
4. **Analyze Local File**: Call `analyze_local_file(file_path, probe_frames=args.probe)`.
   - Print current size (and `last_valid_pts` if `--probe` succeeded).
5. **Connect & Fetch Remote Metadata**:
   - Open `async with TelegramAuthManager(...) as client:`
   - Call `remote = await fetch_remote_media(client, source)`.
   - Display summary table: filename, total size, local bytes present, remaining bytes, percentage already complete.
6. **Build Plan & Pre-Flight Checks**:
   - Call `plan = build_download_plan(analysis, remote, output_override=args.output)`.
   - Handle `current_size > total_size`: warn user clearly and exit (or prompt to restart/truncate only if user explicitly confirms).
   - Call `check_disk_space(plan.local_path.parent, plan.remaining_bytes, plan.total_size, will_remux=config.remux)`.
7. **Execute Download (if `plan.remaining_bytes > 0`)**:
   - Register `SIGINT` handler for clean pause/resume.
   - Call `dl_result = await download_missing_bytes(client, remote, plan, config.chunk_size, config.connections)`.
   - If `dl_result.interrupted`: print resume instructions (`tg-resume -f "<path>" -l "<link>"`) and exit with code `4`.
8. **Finalize Video**:
   - Call `fin_result = finalize_video(plan, remote, remux=config.remux, keep_raw_backup=config.keep_backup)`.
   - Print completion summary: output path, final byte size, remux status, verified duration.
9. **Exit Codes**:
   - `0`: Completed & verified
   - `1`: Unexpected / runtime / remote / finalization error
   - `2`: Invalid CLI arguments or source link
   - `3`: Authentication error
   - `4`: Paused / interrupted cleanly by user or transient drop (safe to resume)
   - `5`: Insufficient disk space

---

## 8. Cross-Platform & Edge-Case Verification Matrix

| Area | Design Safeguard |
|------|------------------|
| **Windows File Locking** | Open local file early in `"r+b"` to detect locks (e.g., player holding `.mp4`) before downloading; use `os.replace()` for atomic swap. |
| **Windows `SIGINT` + `asyncio`** | Handle `KeyboardInterrupt` around `asyncio.run(...)` cleanly and flush/fsync inside `download_missing_bytes`'s `try...finally` block, since `loop.add_signal_handler` is POSIX-only. |
| **2 GB – 4 GB+ Videos** | Python `int` handles 64-bit offsets natively; MTProto `upload.getFile` supports `int64` `offset` in modern Telethon layers. |
| **Non-4KB-Aligned Partial Files** | `aligned_offset = (start_offset // 4096) * 4096` + discarding `skip_leading_bytes` guarantees exact byte continuity regardless of how the original partial file was truncated. |
| **Corrupt Partial File Recovery** | If size verification fails or user passes `--probe` and detects corrupt tail bytes, provide clear option to truncate to `last_valid_byte_end` or restart from byte `0` (out of scope for auto-overwrite without user confirmation). |
