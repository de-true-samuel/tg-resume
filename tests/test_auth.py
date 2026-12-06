"""Unit tests for Phase 2 authentication and credential resolution (auth.py)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)

from auth import TelegramAuthManager, resolve_credentials
from models import AuthError, ConfigError


class FakeTelegramClient:
    """Minimal async stub simulating Telethon's TelegramClient auth surface."""

    def __init__(
        self,
        session: str,
        api_id: int,
        api_hash: str,
        *,
        authorized: bool = True,
        require_2fa: bool = False,
        send_code_error: Exception | None = None,
        sign_in_error: Exception | None = None,
        password_error: Exception | None = None,
        connect_error: Exception | None = None,
    ) -> None:
        self.session = session
        self.api_id = api_id
        self.api_hash = api_hash
        self.authorized = authorized
        self.require_2fa = require_2fa
        self.send_code_error = send_code_error
        self.sign_in_error = sign_in_error
        self.password_error = password_error
        self.connect_error = connect_error
        self.connected = False
        self.disconnected = False
        self.calls: list[tuple[str, Any]] = []

    async def connect(self) -> None:
        self.calls.append(("connect", None))
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    async def is_user_authorized(self) -> bool:
        self.calls.append(("is_user_authorized", None))
        return self.authorized

    async def send_code_request(self, phone: str) -> None:
        self.calls.append(("send_code_request", phone))
        if self.send_code_error is not None:
            raise self.send_code_error

    async def sign_in(self, *, phone: str | None = None, code: str | None = None, password: str | None = None) -> None:
        if password is not None:
            self.calls.append(("sign_in_password", password))
            if self.password_error is not None:
                raise self.password_error
            return

        self.calls.append(("sign_in_code", (phone, code)))
        if self.sign_in_error is not None:
            raise self.sign_in_error
        if self.require_2fa:
            raise SessionPasswordNeededError(request=None)

    async def disconnect(self) -> None:
        self.calls.append(("disconnect", None))
        self.disconnected = True


def test_resolve_credentials_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local_env = tmp_path / "local.env"
    global_env = tmp_path / "global.env"
    local_env.write_text("TG_API_ID=222\nTG_API_HASH=local_hash\n", encoding="utf-8")
    global_env.write_text("TG_API_ID=111\nTG_API_HASH=global_hash\n", encoding="utf-8")

    monkeypatch.delenv("TG_API_ID", raising=False)
    monkeypatch.delenv("TG_API_HASH", raising=False)

    # Local .env overrides global .env
    assert resolve_credentials(env_path=local_env, global_env_path=global_env, prompt_if_missing=False) == (
        222,
        "local_hash",
    )

    # Environment overrides .env files
    monkeypatch.setenv("TG_API_ID", "333")
    monkeypatch.setenv("TG_API_HASH", "env_hash")
    assert resolve_credentials(env_path=local_env, global_env_path=global_env, prompt_if_missing=False) == (
        333,
        "env_hash",
    )

    # Explicit args override everything
    assert resolve_credentials(
        api_id=444,
        api_hash="explicit_hash",
        env_path=local_env,
        global_env_path=global_env,
        prompt_if_missing=False,
    ) == (444, "explicit_hash")


def test_resolve_credentials_prompt_and_save(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TG_API_ID", raising=False)
    monkeypatch.delenv("TG_API_HASH", raising=False)

    global_env = tmp_path / ".tg-resume" / ".env"
    answers = iter(["987654", "my_api_hash", "y"])

    api_id, api_hash = resolve_credentials(
        env_path=tmp_path / "missing.env",
        global_env_path=global_env,
        prompt_if_missing=True,
        save_prompted=True,
        input_fn=lambda _: next(answers),
    )

    assert (api_id, api_hash) == (987654, "my_api_hash")
    saved = global_env.read_text(encoding="utf-8")
    assert "TG_API_ID=987654" in saved
    assert "TG_API_HASH=my_api_hash" in saved


def test_resolve_credentials_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TG_API_ID", raising=False)
    monkeypatch.delenv("TG_API_HASH", raising=False)

    with pytest.raises(ConfigError):
        resolve_credentials(
            env_path=tmp_path / "none.env",
            global_env_path=tmp_path / "none2.env",
            prompt_if_missing=False,
        )

    with pytest.raises(ConfigError):
        resolve_credentials(api_id="not_an_int", api_hash="abc", prompt_if_missing=False)

    with pytest.raises(ConfigError):
        resolve_credentials(api_id=-10, api_hash="abc", prompt_if_missing=False)

    with pytest.raises(ConfigError):
        resolve_credentials(api_id=10, api_hash="   ", prompt_if_missing=False)


async def test_auth_manager_existing_session(tmp_path: Path) -> None:
    session_file = tmp_path / "sessions" / "user.session"
    created_clients: list[FakeTelegramClient] = []

    def factory(session: str, api_id: int, api_hash: str) -> FakeTelegramClient:
        client = FakeTelegramClient(session, api_id, api_hash, authorized=True)
        created_clients.append(client)
        return client

    async with TelegramAuthManager(12345, "hash123", session_file, client_factory=factory) as client:
        assert client.connected is True
        assert session_file.parent.exists()

    assert len(created_clients) == 1
    assert created_clients[0].disconnected is True
    assert ("send_code_request", "+1") not in created_clients[0].calls


async def test_auth_manager_interactive_otp_and_2fa(tmp_path: Path) -> None:
    session_file = tmp_path / "user.session"
    prompts = iter(["+15550001111", "12345"])
    created_clients: list[FakeTelegramClient] = []

    def factory(session: str, api_id: int, api_hash: str) -> FakeTelegramClient:
        client = FakeTelegramClient(session, api_id, api_hash, authorized=False, require_2fa=True)
        created_clients.append(client)
        return client

    manager = TelegramAuthManager(
        12345,
        "hash123",
        session_file,
        input_fn=lambda _: next(prompts),
        password_fn=lambda _: "secret-2fa",
        client_factory=factory,
    )

    async with manager:
        fake = created_clients[0]
        assert ("send_code_request", "+15550001111") in fake.calls
        assert ("sign_in_code", ("+15550001111", "12345")) in fake.calls
        assert ("sign_in_password", "secret-2fa") in fake.calls

    assert created_clients[0].disconnected is True


@pytest.mark.parametrize(
    ("kwargs", "prompts", "password"),
    [
        ({"send_code_error": PhoneNumberInvalidError(request=None)}, ["+bad"], ""),
        ({"send_code_error": FloodWaitError(request=None, capture=30)}, ["+1555"], ""),
        ({"sign_in_error": PhoneCodeInvalidError(request=None)}, ["+1555", "00000"], ""),
        ({"require_2fa": True, "password_error": PasswordHashInvalidError(request=None)}, ["+1555", "12345"], "wrong"),
        ({"connect_error": OSError("connection refused")}, [], ""),
    ],
)
async def test_auth_manager_error_mapping_and_cleanup(
    tmp_path: Path,
    kwargs: dict[str, Any],
    prompts: list[str],
    password: str,
) -> None:
    prompt_iter = iter(prompts)
    created_clients: list[FakeTelegramClient] = []

    def factory(session: str, api_id: int, api_hash: str) -> FakeTelegramClient:
        client = FakeTelegramClient(session, api_id, api_hash, authorized=False, **kwargs)
        created_clients.append(client)
        return client

    manager = TelegramAuthManager(
        12345,
        "hash123",
        tmp_path / "err.session",
        input_fn=lambda _: next(prompt_iter),
        password_fn=lambda _: password,
        client_factory=factory,
    )

    with pytest.raises(AuthError):
        await manager.connect()

    assert created_clients[0].disconnected is True
