# Telegram Partial Video Resumer & Completer — Project Specification

| Field | Value |
|-------|-------|
| **Project Name** | Telegram Partial Video Resumer & Completer |
| **Version** | 1.0 |
| **Date** | December 2026 |
| **Status** | Specification |

---

## 1. Goal

Build a program that allows a user to select a partially downloaded Telegram video, automatically detect how much of the video is already present locally, connect to Telegram, download **only the missing byte range**, append it cleanly, and produce a complete, fully playable video file.

---

## 2. Scope

### In Scope (Version 1.0)
- Select a local partial video file (`.mp4`, `.mkv`, `.part`, etc.).
- Detect current download progress by local file size (and optionally by last playable frame/timestamp).
- Link the local file to the original Telegram message/media.
- Download only the remaining bytes from Telegram starting from the detected offset.
- Append the newly downloaded bytes to the existing file accurately.
- Finalize and remux the video container so it is fully playable and seekable.
- Display real-time download progress and status to the user.
- Support safely pausing/interrupting and resuming if the download is interrupted again.

### Out of Scope (Version 1.0)
- Downloading brand-new videos from scratch (can be added in a future version).
- Graphical User Interface (CLI first; GUI optional later).
- Automatic scanning of entire Telegram chats.
- Video editing or transcoding features beyond completing and remuxing the file.
- Support for encrypted/secret chats.

---

## 3. Core Functional Requirements

| ID | Requirement | Priority |
|----|-------------|----------|
| **FR1** | User can select/specify a local partial video file | Must |
| **FR2** | Program detects current file size of the partial video | Must |
| **FR3** | User provides the original Telegram message link or message ID + chat | Must |
| **FR4** | Program retrieves total file size (and metadata) from Telegram | Must |
| **FR5** | Program calculates the missing byte range | Must |
| **FR6** | Program downloads only the missing bytes from Telegram | Must |
| **FR7** | Program appends the downloaded bytes to the existing file | Must |
| **FR8** | Program verifies the final file size matches Telegram's reported size | Must |
| **FR9** | Program remuxes/fixes the video container (using FFmpeg) so it plays correctly | Must |
| **FR10** | Show real-time download progress (percentage, speed, ETA) | Should |
| **FR11** | Ability to pause/interrupt and safely resume later | Should |
| **FR12** | Detect last playable timestamp/frame via FFmpeg/ffprobe (advanced) | Nice-to-have |

---

## 4. Detailed Execution Flow

```mermaid
flowchart TD
    A[Start CLI Program] --> B[Select & Validate Local Partial File]
    B --> C[Accept Telegram Source Link or Chat + Msg ID]
    C --> D[Authenticate via Saved Session]
    D --> E[Fetch Media Metadata & Total Size]
    E --> F[Analyze Local Progress & Disk Space]
    F --> G{Local Size vs Total Size}
    G -->|local > total| H[Warn User & Abort/Prompt]
    G -->|local == total| I[Skip Download -> Verify & Finalize]
    G -->|local < total| J[Compute Missing Range: start_offset .. total - 1]
    J --> K[Stream Missing Bytes & Append with Progress Bar]
    K -->|Interrupted| L[Flush File & Save State for Safe Resume]
    K -->|Completed| M[Verify Exact Byte Size]
    M --> N[Rename .part & Remux with FFmpeg]
    N --> O[Optional ffprobe Duration Verification]
    O --> P[Done - Notify User]
```

### Step-by-Step Flow
1. **Start Program**: Launch CLI and parse arguments or prompt interactively.
2. **Select Local File**:
   - User provides path to the partial video.
   - Verify the file exists, is a regular file, and is readable/writable.
3. **Get Telegram Source**:
   - User provides either:
     - A Telegram message link (e.g., `https://t.me/c/1234567890/123` or `https://t.me/channel_name/123`), or
     - Chat username/ID + Message ID.
4. **Connect to Telegram**:
   - Authenticate using a saved session (Telethon preferred, or Pyrogram) so login is only required once.
5. **Fetch Media Information**:
   - Resolve the message and extract media metadata: total file size, original file name, MIME type, and Telegram file location.
6. **Analyze Local Progress**:
   - **Primary method**: Compare local file byte size against Telegram total file size.
   - **Optional advanced method**: Run `ffprobe`/`ffmpeg` to find the last valid frame or timestamp (useful if trailing bytes in the partial file are corrupt).
   - **Pre-flight disk check**: Verify sufficient free disk space for remaining bytes (plus remux overhead if writing a remuxed copy).
7. **Calculate Missing Range**:
   - `start_offset = local_file_size`
   - `end_offset = total_size - 1`
8. **Download Missing Part**:
   - Stream bytes from Telegram starting at `start_offset`.
   - Write received chunks in binary append mode (`ab`) and flush safely so interruptions can resume cleanly.
   - Display a real-time progress bar (percentage, transfer speed, ETA).
9. **Finalize File**:
   - Rename from `.part` (if applicable) to the target output filename.
   - Run FFmpeg remux (`ffmpeg -i <input> -c copy -movflags +faststart <output>`) to repair container headers/moov atom and ensure proper playback and seeking.
10. **Verification**:
    - Confirm downloaded file size matches Telegram's `total_size`.
    - Optionally probe duration and stream integrity with `ffprobe`.
11. **Done**: Notify the user with the final output file path and summary.

---

## 5. Technical Architecture

### Recommended Stack
- **Language**: Python 3.10+
- **Telegram Client**: **Telethon** (preferred for low-level byte-offset control) or Pyrogram
- **Media Processing**: **FFmpeg** / `ffprobe` (system-installed binary)
- **Progress Display**: `tqdm`
- **Terminal UI (Optional)**: `rich` for formatted status panels, tables, and logs

### Proposed Project Structure

```text
tg-resume/
├── SPEC.md
├── pyproject.toml / requirements.txt
├── main.py          # CLI entry point & workflow orchestration
├── auth.py          # Telegram API credentials & session management
├── detector.py      # Local file inspection & optional ffprobe analysis
├── downloader.py    # Telegram metadata fetch, byte-range streaming, FloodWait & resume handling
└── finisher.py      # File renaming, FFmpeg remuxing, and final verification
```

### Component Responsibilities

1. **`auth.py` — Telegram Login & Session Management**
   - Load `api_id` and `api_hash` (from environment variables, `.env`, or interactive prompt).
   - Initialize and persist a Telethon `.session` file locally.
   - Handle interactive sign-in (phone number, verification code, optional 2FA password) on first run only.

2. **`detector.py` — Local Partial File Analyzer**
   - Validate local file path, permissions, and readability/writability.
   - Measure exact local byte count (`os.path.getsize` / `Path.stat().st_size`).
   - Check available disk space (`shutil.disk_usage`) against remaining download + remux requirements.
   - *(Optional FR12)* Invoke `ffprobe` to detect the last valid video/audio packet/timestamp and optionally identify trailing corrupt bytes.

3. **`downloader.py` — Byte-Range Downloader & Resume Engine**
   - Parse Telegram message links (`t.me/c/<id>/<msg_id>`, `t.me/<username>/<msg_id>`, topic links) or explicit `(chat, message_id)` inputs.
   - Fetch the target message and validate that it contains downloadable video/document media.
   - Extract `total_size`, `file_name`, `mime_type`, and media location.
   - Stream chunks starting from `start_offset` with `tqdm` progress reporting.
   - Handle chunk-offset alignment requirements of Telegram's MTProto `upload.getFile` (see Section 6).
   - Handle `FloodWaitError` automatically (sleep required seconds + retry) and transient network disconnects.
   - Flush writes cleanly on `KeyboardInterrupt` (Ctrl+C) so pausing and resuming does not corrupt the partial file.

4. **`finisher.py` — Container Remux & Verification**
   - Verify pre-remux byte size matches Telegram's `total_size`.
   - Rename `.part` to final output name (or user-specified output path).
   - Execute FFmpeg remux (`-c copy`, adding `-movflags +faststart` for MP4/MOV containers; container-appropriate copy for MKV).
   - Run final verification (`ffprobe` duration/streams check) and report completion.

5. **`main.py` — CLI Interface & Orchestration**
   - Provide CLI flags (`--file`, `--link`, `--chat`, `--msg-id`, `--output`, `--no-remux`, `--probe`, `--log`) plus interactive prompts when arguments are omitted.
   - Coordinate `auth` → `detector` → `downloader` → `finisher` with clean error reporting and exit codes.

---

## 6. Key Implementation Notes (Engineering Considerations)

- **MTProto Chunk Alignment**: Telegram's `upload.getFile` API requires `offset` to be aligned to 4 KB (4096 bytes) or specific chunk boundaries (up to 512 KB / 1 MB depending on request size). If `local_file_size` is not aligned to the chunk boundary, request from `aligned_offset = (local_file_size // chunk_align) * chunk_align` and discard the first `local_file_size - aligned_offset` overlapping bytes before appending.
- **Safe Remuxing**: FFmpeg cannot reliably edit a file in-place. Remux to a temporary file (e.g., `<name>.remuxing.mp4`), verify exit code and stream validity, then atomically replace or save alongside the original based on user preference.
- **Container-Specific Flags**: `-movflags +faststart` applies to MP4/M4V/MOV containers; for `.mkv` or `.webm`, run `ffmpeg -i <in> -c copy <out>` without MP4-specific flags.
- **2 GB+ Files**: Use 64-bit integer offsets and support up to 2 GB standard (and 4 GB for Telegram Premium) without 32-bit overflow.
- **Multi-Connection Acceleration**: Optional parallel chunk workers or Telethon download optimizations can be added cleanly behind `downloader.py` while writing sequentially or by pre-allocated offset ranges.

---

## 7. Inputs & Outputs

### Inputs
- **Local Partial Video Path**: Path to the incomplete `.mp4`, `.mkv`, `.part`, etc.
- **Telegram Message Reference**:
  - Message URL (e.g., `https://t.me/c/1234567890/123`, `https://t.me/publicchannel/456`), OR
  - Chat username/ID + Message ID.
- **Output Filename** *(Optional)*: Custom destination path/filename.

### Outputs
- Completed, remuxed, playable video file.
- Real-time download progress (bytes transferred, %, speed, ETA).
- Clear status, warning, and error messages.
- Execution log file *(Optional)*.

---

## 8. Error Handling & Edge Cases

| Scenario | Expected Behavior |
|----------|-------------------|
| **Local file larger than Telegram size** | Warn the user clearly and halt before modifying the file; offer option to truncate/restart or inspect. |
| **Local file already equals Telegram size** | Skip downloading remaining bytes and proceed directly to verification & FFmpeg remuxing. |
| **Telegram message/media not found or access denied** | Display a clear, actionable error (e.g., invalid link, missing channel membership, deleted message, or non-video message). |
| **Network interruption / Ctrl+C pause** | Flush buffered bytes to disk, close session cleanly, and inform user they can re-run to resume from the new file size. |
| **Telegram `FloodWaitError`** | Automatically pause for the server-specified duration (with countdown/status) and retry without losing progress. |
| **Corrupted partial file** | Detect size mismatch or `ffprobe` errors; offer user option to restart from byte `0` or truncate to last valid keyframe/frame boundary. |
| **Insufficient disk space** | Check free space before downloading (accounting for remaining bytes + remux temp file) and abort with required vs available space details. |
| **FFmpeg not installed / not on PATH** | Detect early or before finalization; warn user clearly and preserve the completed raw file if FFmpeg is unavailable. |

---

## 9. Non-Functional Requirements

- **Large File Support**: Must reliably handle files up to at least **2 GB** (Telegram standard limit; compatible with 4 GB Premium limit).
- **Cross-Platform**: Must run cleanly on **Windows, Linux, and macOS** (using `pathlib`, binary file I/O, and cross-platform process invocation).
- **Performance**: Download as fast as Telegram's rate limits allow (support multiple connections / tuned chunk sizes where possible).
- **Session Persistence**: Persist Telegram authentication locally so the user does not need to log in on every run.
- **Maintainability**: Clean, modular, well-commented Python code with clear separation of concerns across `auth.py`, `detector.py`, `downloader.py`, `finisher.py`, and `main.py`.
