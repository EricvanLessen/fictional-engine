from __future__ import annotations

import asyncio
import base64
import getpass
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telethon import TelegramClient, events  # type: ignore[import-untyped]
from telethon.errors import FloodWaitError  # type: ignore[import-untyped]
from telethon.tl.patched import Message  # type: ignore[import-untyped]

from fictional_engine.adapters.telegram.mtproto_adapter import TelegramReconnectableError
from fictional_engine.application.telegram_runtime import (
    TelegramChannelPosition,
    TelegramIncomingMessage,
)


@dataclass(frozen=True)
class TelegramDialogSummary:
    dialog_id: int
    title: str | None


class TelethonUserSessionClient:
    def __init__(
        self,
        *,
        api_id: int,
        api_hash: str,
        session_path: Path,
        phone_number: str | None,
        overlap: int = 25,
    ) -> None:
        self._api_id = api_id
        self._api_hash = api_hash
        self._session_path = session_path
        self._phone_number = phone_number
        self._overlap = overlap
        self._client: TelegramClient | None = None

    async def connect(self) -> None:
        client = self._build_client()
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("telegram session is not authorized; run login first")

    async def disconnect(self) -> None:
        if self._client is not None:
            await self._client.disconnect()

    async def login(self) -> None:
        if self._phone_number is None:
            raise RuntimeError("TELEGRAM_PHONE_NUMBER is required for login")

        client = self._build_client()
        await client.connect()
        await _restrict_owner_only(self._session_path)

        if await client.is_user_authorized():
            return

        sent = await client.send_code_request(self._phone_number)
        code = await _prompt("Telegram code: ")

        try:
            await client.sign_in(
                phone=self._phone_number,
                code=code,
                phone_code_hash=sent.phone_code_hash,
            )
        except Exception as exc:
            # Telethon raises SessionPasswordNeededError for 2FA.
            if exc.__class__.__name__ != "SessionPasswordNeededError":
                raise
            password = await _prompt_secret("Telegram 2FA password: ")
            await client.sign_in(password=password)

        await _restrict_owner_only(self._session_path)

    async def list_dialogs(self) -> list[TelegramDialogSummary]:
        client = self._build_client()
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("telegram session is not authorized; run login first")

        dialogs: list[TelegramDialogSummary] = []
        async for dialog in client.iter_dialogs():
            dialogs.append(TelegramDialogSummary(dialog_id=dialog.id, title=dialog.title))
        return dialogs

    async def iter_channel_messages(
        self,
        *,
        channel_id: int,
        after_position: TelegramChannelPosition | None,
        catchup_limit: int,
    ) -> AsyncIterator[TelegramIncomingMessage]:
        client = self._require_client()
        try:
            entity = await client.get_entity(channel_id)
        except FloodWaitError as exc:
            raise TelegramReconnectableError(
                "telegram flood wait",
                retry_after_seconds=float(exc.seconds),
            ) from exc

        queue: asyncio.Queue[Message] = asyncio.Queue()
        buffered: list[Message] = []
        catching_up = True

        async def receive(event: Any) -> None:
            if _is_supported_message(event.message, channel_id=channel_id):
                if catching_up:
                    buffered.append(event.message)
                else:
                    queue.put_nowait(event.message)

        new_message = events.NewMessage(chats=entity)
        edited_message = events.MessageEdited(chats=entity)
        client.add_event_handler(receive, new_message)
        client.add_event_handler(receive, edited_message)
        try:
            history = await self._catchup_messages(
                channel_id=channel_id,
                entity=entity,
                after_position=after_position,
                catchup_limit=catchup_limit,
            )
            for message in sorted([*history, *buffered], key=_message_sort_key):
                queue.put_nowait(message)
            catching_up = False

            while True:
                next_message = asyncio.create_task(queue.get())
                try:
                    done, _ = await asyncio.wait(
                        (next_message, client.disconnected), return_when=asyncio.FIRST_COMPLETED
                    )
                    if next_message in done:
                        yield _to_incoming(next_message.result(), channel_id=channel_id)
                    else:
                        await client.disconnected
                        raise TelegramReconnectableError("telegram disconnected")
                finally:
                    if not next_message.done():
                        next_message.cancel()
                    await asyncio.gather(next_message, return_exceptions=True)
        finally:
            client.remove_event_handler(receive, new_message)
            client.remove_event_handler(receive, edited_message)

    async def _catchup_messages(
        self,
        *,
        channel_id: int,
        entity: Any,
        after_position: TelegramChannelPosition | None,
        catchup_limit: int,
    ) -> list[Message]:
        client = self._require_client()
        limit = max(catchup_limit, 1)
        min_id = 0
        if after_position is not None:
            min_id = max(after_position.last_message_id - self._overlap, 0)

        try:
            fetched = [
                item
                async for item in client.iter_messages(entity, limit=limit + 1, min_id=min_id)
            ]
        except FloodWaitError as exc:
            raise TelegramReconnectableError(
                "telegram flood wait",
                retry_after_seconds=float(exc.seconds),
            ) from exc

        if after_position is not None and len(fetched) > limit:
            raise RuntimeError("telegram catch-up limit exceeded; manual reconciliation required")
        messages = [
            item for item in fetched[:limit] if _is_supported_message(item, channel_id=channel_id)
        ]
        messages.sort(key=_message_sort_key)
        return messages

    def _build_client(self) -> TelegramClient:
        if self._client is None:
            self._session_path.parent.mkdir(parents=True, exist_ok=True)
            filename = _session_filename(self._session_path)
            fd = os.open(filename, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            self._client = TelegramClient(
                str(self._session_path),
                self._api_id,
                self._api_hash,
                auto_reconnect=False,
            )
        return self._client

    def _require_client(self) -> TelegramClient:
        client = self._client
        if client is None:
            raise RuntimeError("telegram client is not connected")
        return client


def _to_incoming(message: Message, *, channel_id: int) -> TelegramIncomingMessage:
    edit_date = _to_utc(message.edit_date)
    message_date = _to_utc(message.date)
    if message_date is None:
        raise ValueError("telegram message missing date")
    source_payload = _normalize_payload(message.to_dict())
    if not isinstance(source_payload, dict):
        raise ValueError("telegram message payload must be a mapping")
    media = source_payload.get("media")
    return TelegramIncomingMessage(
        channel_id=channel_id,
        message_id=message.id,
        message_date=message_date,
        edit_date=edit_date,
        sender_name=None,
        channel_title=None,
        text=message.message,
        caption=message.message,
        media_metadata={"media": media} if media is not None else {},
        telegram_metadata={"source": "telethon"},
        source_payload=source_payload,
    )


def _extract_chat_id(message: Message) -> int | None:
    chat_id = getattr(message, "chat_id", None)
    return int(chat_id) if chat_id is not None else None


def _normalize_payload(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, (list, tuple)):
        return [_normalize_payload(item) for item in value]
    if isinstance(value, dict):
        return {key: _normalize_payload(item) for key, item in value.items()}
    if hasattr(value, "to_dict"):
        return _normalize_payload(value.to_dict())
    raise TypeError("unsupported telegram payload value")


def _to_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _message_sort_key(message: Message) -> tuple[datetime, int]:
    date_value = _to_utc(message.edit_date) or _to_utc(message.date)
    assert date_value is not None
    return date_value, message.id


def _is_supported_message(message: Message, *, channel_id: int) -> bool:
    chat_id = _extract_chat_id(message)
    if chat_id is None:
        return False
    if int(chat_id) != int(channel_id):
        return False
    if message.id is None or message.date is None:
        return False
    return bool(message.message or getattr(message, "media", None) is not None)


async def _restrict_owner_only(session_path: Path) -> None:
    def chmod() -> None:
        try:
            _session_filename(session_path).chmod(0o600)
        except FileNotFoundError:
            return

    await asyncio.to_thread(chmod)


async def _prompt(message: str) -> str:
    return (await asyncio.to_thread(input, message)).strip()


async def _prompt_secret(message: str) -> str:
    return (await asyncio.to_thread(getpass.getpass, message)).strip()


def _session_filename(session_path: Path) -> Path:
    if str(session_path).endswith(".session"):
        return session_path
    return Path(f"{session_path}.session")
