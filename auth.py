"""Telegram API credential resolution and session authentication manager."""

from __future__ import annotations

import getpass
import logging
import os
from pathlib import Path
from typing import Any, Callable

from dotenv import dotenv_values
from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    RPCError,
    SessionPasswordNeededError,
)

from models import AuthError, ConfigError, DEFAULT_SESSION_DIR, DEFAULT_SESSION_PATH

logger = logging.getLogger("tg_resume.auth")

DEFAULT_GLOBAL_ENV_PATH = DEFAULT_SESSION_DIR / ".env"


def _parse_api_id(raw_id: int | str) -> int:
    try:
        value = int(str(raw_id).strip())
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Invalid TG_API_ID '{raw_id}': must be a positive integer.") from exc
    if value <= 0:
        raise ConfigError("Invalid TG_API_ID: must be a positive integer.")
    return value


def _validate_api_hash(raw_hash: str) -> str:
    cleaned = raw_hash.strip()
    if not cleaned:
        raise ConfigError("Invalid TG_API_HASH: must be a non-empty string.")
    return cleaned


def _save_credentials_env(env_file: Path, api_id: int, api_hash: str) -> None:
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text(
        f"TG_API_ID={api_id}\nTG_API_HASH={api_hash}\n",
        encoding="utf-8",
    )
    if os.name != "nt":
        os.chmod(env_file, 0o600)


def resolve_credentials(
    api_id: int | str | None = None,
    api_hash: str | None = None,
    *,
    env_path: Path | None = None,
    global_env_path: Path = DEFAULT_GLOBAL_ENV_PATH,
    prompt_if_missing: bool = True,
    save_prompted: bool = True,
    input_fn: Callable[[str], str] = input,
) -> tuple[int, str]:
    """Resolve and validate Telegram API credentials.

    Priority order:
      1. Explicit function arguments
      2. Process environment variables (TG_API_ID, TG_API_HASH)
      3. Local .env file (or explicit env_path)
      4. Global ~/.tg-resume/.env file
      5. Interactive prompt (if prompt_if_missing=True)
    """
    local_env = env_path if env_path is not None else (Path.cwd() / ".env")
    local_values = dotenv_values(local_env) if local_env.is_file() else {}
    global_values = dotenv_values(global_env_path) if global_env_path.is_file() else {}

    raw_id: int | str | None = (
        api_id
        if api_id is not None
        else os.environ.get("TG_API_ID")
        or local_values.get("TG_API_ID")
        or global_values.get("TG_API_ID")
    )
    raw_hash: str | None = (
        api_hash
        if api_hash is not None
        else os.environ.get("TG_API_HASH")
        or local_values.get("TG_API_HASH")
        or global_values.get("TG_API_HASH")
    )

    prompted = False
    if raw_id is None or str(raw_id).strip() == "":
        if not prompt_if_missing:
            raise ConfigError(
                "Missing TG_API_ID. Set TG_API_ID in the environment or .env file "
                "(obtain one at https://my.telegram.org)."
            )
        raw_id = input_fn("Enter Telegram API ID (from https://my.telegram.org): ")
        prompted = True

    if raw_hash is None or not raw_hash.strip():
        if not prompt_if_missing:
            raise ConfigError(
                "Missing TG_API_HASH. Set TG_API_HASH in the environment or .env file "
                "(obtain one at https://my.telegram.org)."
            )
        raw_hash = input_fn("Enter Telegram API Hash: ")
        prompted = True

    parsed_id = _parse_api_id(raw_id)
    parsed_hash = _validate_api_hash(raw_hash)

    if prompted and save_prompted:
        answer = input_fn(f"Save credentials to {global_env_path}? [Y/n]: ").strip().lower()
        if answer in ("", "y", "yes"):
            _save_credentials_env(global_env_path, parsed_id, parsed_hash)
            logger.info("Saved API credentials to %s", global_env_path)

    return parsed_id, parsed_hash


class TelegramAuthManager:
    """Manages Telethon client connection, interactive login, and session persistence."""

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        session_path: Path = DEFAULT_SESSION_PATH,
        *,
        input_fn: Callable[[str], str] = input,
        password_fn: Callable[[str], str] = getpass.getpass,
        client_factory: Callable[[str, int, str], Any] | None = None,
    ) -> None:
        self.api_id = _parse_api_id(api_id)
        self.api_hash = _validate_api_hash(api_hash)
        self.session_path = session_path.expanduser().resolve()
        self._input_fn = input_fn
        self._password_fn = password_fn
        self._client_factory = client_factory or TelegramClient
        self._client: Any | None = None

    async def connect(self) -> Any:
        """Connect to Telegram and authenticate interactively if session is not authorized."""
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        client = self._client_factory(str(self.session_path), self.api_id, self.api_hash)
        self._client = client

        try:
            await client.connect()
            if not await client.is_user_authorized():
                logger.info("No active Telegram session at %s; starting login.", self.session_path)
                await self._authenticate_interactive(client)
            else:
                logger.info("Authenticated using saved session: %s", self.session_path)
            return client
        except AuthError:
            await self.disconnect()
            raise
        except OSError as exc:
            await self.disconnect()
            raise AuthError(f"Network error while connecting to Telegram: {exc}") from exc
        except RPCError as exc:
            await self.disconnect()
            raise AuthError(f"Telegram RPC error during authentication: {exc}") from exc

    async def _authenticate_interactive(self, client: Any) -> None:
        phone = self._input_fn("Enter phone number (with country code, e.g. +15551234567): ").strip()
        if not phone:
            raise AuthError("Phone number cannot be empty.")

        try:
            await client.send_code_request(phone)
        except PhoneNumberInvalidError as exc:
            raise AuthError("Invalid phone number. Include country code (e.g. +15551234567).") from exc
        except FloodWaitError as exc:
            raise AuthError(
                f"Telegram rate-limited login attempts. Wait {exc.seconds} seconds before retrying."
            ) from exc

        code = self._input_fn("Enter the verification code sent by Telegram: ").strip()
        if not code:
            raise AuthError("Verification code cannot be empty.")

        try:
            await client.sign_in(phone=phone, code=code)
        except SessionPasswordNeededError:
            password = self._password_fn("Enter your Telegram 2FA password: ")
            if not password:
                raise AuthError("2FA password cannot be empty.")
            try:
                await client.sign_in(password=password)
            except PasswordHashInvalidError as exc:
                raise AuthError("Incorrect Telegram 2FA password.") from exc
        except PhoneCodeInvalidError as exc:
            raise AuthError("Invalid Telegram verification code.") from exc
        except PhoneCodeExpiredError as exc:
            raise AuthError("Telegram verification code expired. Please run again to request a new code.") from exc
        except FloodWaitError as exc:
            raise AuthError(
                f"Telegram rate-limited sign-in. Wait {exc.seconds} seconds before retrying."
            ) from exc

    async def disconnect(self) -> None:
        """Disconnect the active Telethon client if connected."""
        if self._client is not None:
            try:
                await self._client.disconnect()
            finally:
                self._client = None

    async def __aenter__(self) -> Any:
        return await self.connect()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.disconnect()
