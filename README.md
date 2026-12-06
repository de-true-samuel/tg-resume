# tg-resume — Telegram Partial Video Resumer & Completer

Resume partially downloaded Telegram videos (`.mp4`, `.mkv`, `.part`, etc.) by detecting how much of the file is already on disk, downloading **only the missing byte range** from Telegram, appending cleanly, and remuxing the container with FFmpeg for full playback and seeking.

---

## Features

- **Byte-exact resume**: Measures local file size and automatically aligns to Telegram's 4 KB MTProto boundaries (`upload.getFile`) without duplicating or corrupting bytes.
- **Supports private & public links**: Works with `https://t.me/c/<id>/<msg>`, `https://t.me/<channel>/<msg>`, forum topic URLs, or `--chat` + `--msg-id`.
- **Pause & resume safely**: Press `Ctrl+C` at any time; writes are flushed and synced (`fsync`) to disk so re-running picks up right where it stopped.
- **Optional multi-connection speedup**: Use `--connections 2..4` with contiguous sliding-window assembly so disk progress remains sequential and interrupt-safe.
- **FFmpeg container repair**: Remuxes losslessly (`-c copy`, adding `-movflags +faststart` for MP4/MOV/M4V) and verifies playable streams with `ffprobe`.
- **Optional frame probing (`--probe`)**: Inspects the last valid video packet timestamp/byte position via `ffprobe` before resuming.

---

## Prerequisites

1. **Python 3.10+**
2. **FFmpeg & ffprobe** installed and available on your system `PATH` (for container remuxing and `--probe`).
   - Windows: Download FFmpeg and add its `bin` folder to `PATH` (e.g., `C:\ffmpeg\...\bin`), or install via `winget install Gyan.FFmpeg`.
   - macOS: `brew install ffmpeg`
   - Linux (Debian/Ubuntu): `sudo apt install ffmpeg`
3. **Telegram API Credentials** (`api_id` and `api_hash`) from [https://my.telegram.org](https://my.telegram.org) -> *API development tools*.

---

## Installation

```bash
git clone https://github.com/de-true-samuel/tg-resume.git
cd tg-resume
python -m venv .venv
```

Activate the virtual environment and install:

- **Windows (PowerShell):**
  ```powershell
  .\.venv\Scripts\Activate.ps1
  pip install -e .
  ```
- **Linux / macOS:**
  ```bash
  source .venv/bin/activate
  pip install -e .
  ```

### Configure Credentials

Copy `.env.example` to `.env` and fill in your credentials, or set `TG_API_ID` / `TG_API_HASH` in your environment. If omitted, `tg-resume` will prompt on first run and can save them to `~/.tg-resume/.env`.

```env
TG_API_ID=12345678
TG_API_HASH=0123456789abcdef0123456789abcdef
```

On the first connection, Telethon will prompt for your phone number, login code, and (if enabled) 2FA password, saving your session to `~/.tg-resume/tg_resume.session`.

---

## Usage

### Interactive Mode

```bash
tg-resume
```

### With CLI Arguments

```bash
# Resume using a Telegram message link
tg-resume -f "downloads/lecture.mp4.part" -l "https://t.me/c/1234567890/456"

# Resume using chat username/ID + message ID with 3 parallel connections
tg-resume -f "video.mkv.part" -c "@my_channel" -m 789 --connections 3

# Inspect last valid video timestamp first, save to a custom output file, and keep a log
tg-resume -f "clip.part" -l "https://t.me/my_channel/42" -o "completed/clip.mp4" --probe --log resume.log
```

### CLI Options

| Flag | Description | Default |
|------|-------------|---------|
| `-f, --file` | Path to local partial video file | Interactive prompt |
| `-l, --link` | Telegram message URL (`https://t.me/...`) | Interactive prompt |
| `-c, --chat` | Telegram chat username or numeric ID | `None` |
| `-m, --msg-id` | Telegram message ID | `None` |
| `-o, --output` | Desired final output file path | Derived from `.part` / remote name |
| `--connections` | Parallel download connections (`1`–`4`) | `1` |
| `--chunk-size` | MTProto chunk size (`65536`, `131072`, `262144`, `524288`) | `524288` |
| `--no-remux` | Skip FFmpeg container remuxing | `False` |
| `--probe` | Run `ffprobe` on partial file before downloading | `False` |
| `--keep-backup` | Keep un-remuxed raw file after remuxing | `False` |
| `--session` | Custom Telethon `.session` file path | `~/.tg-resume/tg_resume.session` |
| `--log` | Write detailed logs to file | `None` |

### Exit Codes

| Code | Meaning |
|------|---------|
| `0` | Completed and verified |
| `1` | Runtime, file access, remote media, or FFmpeg error |
| `2` | Invalid CLI arguments, source link, or configuration |
| `3` | Telegram authentication error |
| `4` | Paused / interrupted cleanly by user (safe to resume) |
| `5` | Insufficient disk space |

---

## Running Tests

```bash
pip install -e ".[dev]"
pytest -v
```
