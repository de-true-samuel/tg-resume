"""CLI entry point and end-to-end orchestration for tg-resume."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from auth import TelegramAuthManager, resolve_credentials
from detector import analyze_local_file, build_download_plan, check_disk_space
from downloader import download_missing_bytes, fetch_remote_media, parse_telegram_source
from finisher import finalize_video
from models import (
    AppConfig,
    AuthError,
    ConfigError,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_SESSION_PATH,
    InsufficientSpaceError,
    ResumeError,
    SourceParseError,
    VALID_CHUNK_SIZES,
)
from utils import format_bytes, format_duration, setup_logging

EXIT_OK = 0
EXIT_RUNTIME_ERROR = 1
EXIT_INVALID_INPUT = 2
EXIT_AUTH_ERROR = 3
EXIT_INTERRUPTED = 4
EXIT_DISK_SPACE_ERROR = 5

logger = logging.getLogger("tg_resume.main")


def build_parser() -> argparse.ArgumentParser:
    """Create and configure the command-line argument parser."""
    parser = argparse.ArgumentParser(
        prog="tg-resume",
        description="Resume and complete partially downloaded Telegram videos.",
    )
    parser.add_argument("-f", "--file", type=Path, help="Path to local partial video file")
    parser.add_argument("-l", "--link", type=str, help="Telegram message URL (https://t.me/...)")
    parser.add_argument("-c", "--chat", type=str, help="Telegram chat username or numeric ID")
    parser.add_argument("-m", "--msg-id", type=int, help="Telegram message ID")
    parser.add_argument("-o", "--output", type=Path, help="Desired final output file path")
    parser.add_argument(
        "--connections",
        type=int,
        default=1,
        choices=[1, 2, 3, 4],
        help="Parallel download connections (1-4, default: 1)",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=DEFAULT_CHUNK_SIZE,
        choices=list(VALID_CHUNK_SIZES),
        help=f"MTProto chunk size in bytes (default: {DEFAULT_CHUNK_SIZE})",
    )
    parser.add_argument("--no-remux", action="store_true", help="Skip FFmpeg container remuxing")
    parser.add_argument(
        "--probe",
        action="store_true",
        help="Run ffprobe on the local partial file before downloading",
    )
    parser.add_argument(
        "--keep-backup",
        action="store_true",
        help="Keep the un-remuxed raw file after remuxing",
    )
    parser.add_argument(
        "--session",
        type=Path,
        default=DEFAULT_SESSION_PATH,
        help=f"Path to Telethon .session file (default: {DEFAULT_SESSION_PATH})",
    )
    parser.add_argument("--log", type=Path, help="Write detailed logs to a file")
    parser.add_argument("--api-id", type=int, default=None, help="Telegram API ID override")
    parser.add_argument("--api-hash", type=str, default=None, help="Telegram API Hash override")
    return parser


def _strip_quotes(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        return cleaned[1:-1].strip()
    return cleaned


def _collect_interactive_inputs(
    args: argparse.Namespace,
    input_fn: Callable[[str], str],
) -> tuple[Path, str | None, str | None, int | None]:
    file_path = args.file
    if file_path is None:
        raw_file = _strip_quotes(input_fn("Enter path to partial local video file: "))
        if not raw_file:
            raise SourceParseError("Local file path cannot be empty.")
        file_path = Path(raw_file)

    link = args.link
    chat = args.chat
    msg_id = args.msg_id

    if not link and (not chat or msg_id is None):
        raw_link = input_fn(
            "Enter Telegram message link (or press Enter to provide chat + message ID): "
        ).strip()
        if raw_link:
            link = raw_link
        else:
            if not chat:
                chat = input_fn("Enter Telegram chat username or ID: ").strip()
            if msg_id is None:
                raw_msg = input_fn("Enter Telegram message ID: ").strip()
                try:
                    msg_id = int(raw_msg)
                except ValueError as exc:
                    raise SourceParseError(f"Invalid message ID '{raw_msg}': must be an integer.") from exc

    return file_path, link, chat, msg_id


def _render_summary_table(
    console: Console,
    *,
    local_path: Path,
    current_size: int,
    remote_name: str,
    total_size: int,
    remaining_bytes: int,
    final_path: Path,
) -> None:
    pct = (current_size / total_size * 100.0) if total_size > 0 else 100.0
    table = Table(title="Resume Summary", show_header=False, border_style="cyan")
    table.add_column("Field", style="bold")
    table.add_column("Value")
    table.add_row("Local File", str(local_path))
    table.add_row("Remote File", remote_name)
    table.add_row("Downloaded So Far", f"{format_bytes(current_size)} ({current_size:,} B, {pct:.1f}%)")
    table.add_row("Total Size", f"{format_bytes(total_size)} ({total_size:,} B)")
    table.add_row("Remaining", f"{format_bytes(remaining_bytes)} ({remaining_bytes:,} B)")
    table.add_row("Target Output", str(final_path))
    console.print(table)


async def async_main(
    args: argparse.Namespace,
    *,
    console: Console | None = None,
    input_fn: Callable[[str], str] = input,
    auth_manager_factory: Callable[..., Any] = TelegramAuthManager,
    credential_resolver: Callable[..., tuple[int, str]] = resolve_credentials,
) -> int:
    """Execute the full tg-resume pipeline and return an exit status code."""
    out = console or Console()
    setup_logging(log_file=args.log, level=logging.INFO)

    try:
        file_path, link, chat, msg_id = _collect_interactive_inputs(args, input_fn)
        source = parse_telegram_source(link=link, chat=chat, message_id=msg_id)
        analysis = analyze_local_file(file_path, probe_frames=args.probe)

        if args.probe:
            if analysis.last_valid_pts is not None:
                out.print(
                    f"[cyan]Probe:[/cyan] last valid video timestamp "
                    f"{format_duration(analysis.last_valid_pts)} "
                    f"(byte end {analysis.last_valid_byte_end:,})"
                )
            elif analysis.probe_error:
                out.print(f"[yellow]Probe note:[/yellow] {analysis.probe_error}")

        api_id, api_hash = credential_resolver(
            api_id=args.api_id,
            api_hash=args.api_hash,
            input_fn=input_fn,
        )
        config = AppConfig(
            api_id=api_id,
            api_hash=api_hash,
            session_path=args.session,
            chunk_size=args.chunk_size,
            connections=args.connections,
            remux=not args.no_remux,
            probe_frames=args.probe,
            keep_raw_backup=args.keep_backup,
            log_file=args.log,
        )

        async with auth_manager_factory(
            config.api_id,
            config.api_hash,
            config.session_path,
            input_fn=input_fn,
        ) as client:
            remote = await fetch_remote_media(client, source)
            plan = build_download_plan(analysis, remote, output_override=args.output)

            _render_summary_table(
                out,
                local_path=plan.local_path,
                current_size=plan.start_offset,
                remote_name=remote.file_name,
                total_size=plan.total_size,
                remaining_bytes=plan.remaining_bytes,
                final_path=plan.final_path,
            )

            check_disk_space(
                plan.local_path.parent,
                plan.remaining_bytes,
                plan.total_size,
                will_remux=config.remux,
            )

            if plan.remaining_bytes == 0:
                out.print("[green]Local file already matches Telegram's byte size. Proceeding to finalization.[/green]")
            else:
                dl_result = await download_missing_bytes(
                    client,
                    remote,
                    plan,
                    chunk_size=config.chunk_size,
                    connections=config.connections,
                )
                if dl_result.interrupted or not dl_result.completed:
                    resume_ref = f'-l "{link}"' if link else f'-c "{source.chat}" -m {source.message_id}'
                    out.print(
                        Panel(
                            f"Paused safely at [bold]{format_bytes(dl_result.final_size)}[/bold] "
                            f"({dl_result.final_size:,} / {plan.total_size:,} bytes).\n"
                            f'Resume later with:\n  tg-resume -f "{plan.local_path}" {resume_ref}',
                            title="Download Paused",
                            border_style="yellow",
                        )
                    )
                    return EXIT_INTERRUPTED

        fin_result = finalize_video(
            plan,
            remote,
            remux=config.remux,
            keep_raw_backup=config.keep_raw_backup,
        )

        duration_str = format_duration(fin_result.verified_duration_sec)
        remux_label = "Yes (FFmpeg copy)" if fin_result.remuxed else "No"
        out.print(
            Panel(
                f"[bold green]Video completed successfully![/bold green]\n"
                f"Output: [cyan]{fin_result.output_path}[/cyan]\n"
                f"Final Size: {format_bytes(fin_result.final_size)} ({fin_result.final_size:,} bytes)\n"
                f"Remuxed: {remux_label}\n"
                f"Verified Duration: {duration_str}",
                title="Done",
                border_style="green",
            )
        )
        return EXIT_OK

    except (SourceParseError, ConfigError) as exc:
        out.print(f"[bold red]Input/Config Error:[/bold red] {exc}")
        return EXIT_INVALID_INPUT
    except AuthError as exc:
        out.print(f"[bold red]Authentication Error:[/bold red] {exc}")
        return EXIT_AUTH_ERROR
    except InsufficientSpaceError as exc:
        out.print(f"[bold red]Disk Space Error:[/bold red] {exc}")
        return EXIT_DISK_SPACE_ERROR
    except ResumeError as exc:
        out.print(f"[bold red]Error:[/bold red] {exc}")
        return EXIT_RUNTIME_ERROR


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    console: Console | None = None,
    input_fn: Callable[[str], str] = input,
    auth_manager_factory: Callable[..., Any] = TelegramAuthManager,
    credential_resolver: Callable[..., tuple[int, str]] = resolve_credentials,
) -> int:
    """Parse CLI arguments and run the async pipeline with KeyboardInterrupt safety."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    out = console or Console()

    try:
        return asyncio.run(
            async_main(
                args,
                console=out,
                input_fn=input_fn,
                auth_manager_factory=auth_manager_factory,
                credential_resolver=credential_resolver,
            )
        )
    except KeyboardInterrupt:
        out.print("\n[yellow]Interrupted by user.[/yellow]")
        return EXIT_INTERRUPTED


def cli_entry() -> None:
    """Console script entry point registered in pyproject.toml."""
    sys.exit(run_cli())


if __name__ == "__main__":
    cli_entry()
