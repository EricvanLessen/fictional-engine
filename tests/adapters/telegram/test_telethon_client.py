from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.orm import Session, sessionmaker

from fictional_engine.adapters.persistence.raw_message_repository import (
    SqlAlchemyRawMessageRepository,
)
from fictional_engine.adapters.telegram.telethon_client import (
    TelethonUserSessionClient,
    _message_sort_key,
    _prompt_secret,
    _to_incoming,
)
from fictional_engine.application.ingestion import RawMessageIngestionService
from fictional_engine.application.telegram_runtime import (
    TelegramChannelPosition,
    TelegramIncomingMessage,
)


@dataclass
class _StubMessage:
    id: int
    date: datetime
    edit_date: datetime | None


def test_message_sort_key_prefers_edit_date_then_message_id() -> None:
    old = _StubMessage(
        id=100,
        date=datetime(2026, 9, 14, 12, 0, tzinfo=UTC),
        edit_date=None,
    )
    edited = _StubMessage(
        id=100,
        date=datetime(2026, 9, 14, 12, 0, tzinfo=UTC),
        edit_date=datetime(2026, 9, 14, 12, 5, tzinfo=UTC),
    )
    later = _StubMessage(
        id=101,
        date=datetime(2026, 9, 14, 12, 4, tzinfo=UTC),
        edit_date=None,
    )

    ordered = sorted([later, old, edited], key=_message_sort_key)

    assert [item.id for item in ordered] == [100, 101, 100]
    assert ordered[2].edit_date is not None


class FakeMessage:
    def __init__(self, message_id: int, *, edited: bool = False, chat_id: int = 777000) -> None:
        self.id = message_id
        self.date = datetime(2026, 9, 14, 12, 0, tzinfo=UTC)
        self.edit_date = datetime(2026, 9, 14, 12, 1, tzinfo=UTC) if edited else None
        self.chat_id = chat_id
        self.message = "Synthetic test message"
        self.media = None

    def to_dict(self) -> dict[str, Any]:
        path = Path(__file__).resolve().parents[3] / "fixtures" / "telegram"
        path /= "telethon-payload-regression.json"
        return cast(dict[str, Any], json.loads(path.read_text()))


class FakeTelethon:
    def __init__(self) -> None:
        self.handlers: list[Any] = []
        self.disconnected: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.history_done = asyncio.Event()

    async def get_entity(self, channel_id: int) -> int:
        return channel_id

    def add_event_handler(self, handler: Any, event: Any) -> None:
        self.handlers.append(handler)

    def remove_event_handler(self, handler: Any, event: Any) -> None:
        self.handlers.remove(handler)

    async def iter_messages(self, entity: Any, **kwargs: Any) -> Any:
        assert len(self.handlers) == 2
        await self.handlers[0](SimpleNamespace(message=FakeMessage(102)))
        yield FakeMessage(101)
        self.history_done.set()


@pytest.mark.asyncio
async def test_catchup_handoff_and_live_message_and_edit() -> None:
    fake = FakeTelethon()
    client = TelethonUserSessionClient(
        api_id=1, api_hash="test", session_path=Path("unused"), phone_number=None
    )
    client._client = fake
    stream = cast(
        AsyncGenerator[TelegramIncomingMessage, None],
        client.iter_channel_messages(channel_id=777000, after_position=None, catchup_limit=20),
    )
    assert (await asyncio.wait_for(anext(stream), 1)).message_id == 101
    assert fake.history_done.is_set()
    assert (await asyncio.wait_for(anext(stream), 1)).message_id == 102
    await fake.handlers[0](SimpleNamespace(message=FakeMessage(103)))
    await fake.handlers[1](SimpleNamespace(message=FakeMessage(103, edited=True)))
    await fake.handlers[0](SimpleNamespace(message=FakeMessage(104, chat_id=999)))
    assert (await asyncio.wait_for(anext(stream), 1)).message_id == 103
    edit = await asyncio.wait_for(anext(stream), 1)
    assert edit.message_id == 103 and edit.is_edit
    await stream.aclose()
    assert not fake.handlers


@pytest.mark.asyncio
async def test_handoff_orders_buffered_original_before_history_edit() -> None:
    class EditedHistory(FakeTelethon):
        async def iter_messages(self, entity: Any, **kwargs: Any) -> Any:
            await self.handlers[0](SimpleNamespace(message=FakeMessage(101)))
            yield FakeMessage(101, edited=True)

    fake = EditedHistory()
    client = TelethonUserSessionClient(
        api_id=1, api_hash="test", session_path=Path("unused"), phone_number=None
    )
    client._client = fake
    stream = cast(
        AsyncGenerator[TelegramIncomingMessage, None],
        client.iter_channel_messages(channel_id=777000, after_position=None, catchup_limit=20),
    )
    assert not (await anext(stream)).is_edit
    assert (await anext(stream)).is_edit
    await stream.aclose()


@pytest.mark.asyncio
async def test_catchup_limit_gap_fails_before_emitting_updates() -> None:
    class LargeHistory(FakeTelethon):
        async def iter_messages(self, entity: Any, **kwargs: Any) -> Any:
            for message_id in (103, 102, 101):
                yield FakeMessage(message_id)

    fake = LargeHistory()
    client = TelethonUserSessionClient(
        api_id=1, api_hash="test", session_path=Path("unused"), phone_number=None
    )
    client._client = fake
    position = TelegramChannelPosition(777000, 100, datetime(2026, 9, 14, tzinfo=UTC))
    stream = client.iter_channel_messages(
        channel_id=777000, after_position=position, catchup_limit=2
    )
    with pytest.raises(RuntimeError, match="catch-up limit exceeded"):
        await anext(stream)
    assert not fake.handlers


def test_complete_payload_survives_ingestion(
    migrated_session_factory: sessionmaker[Session],
) -> None:
    message = FakeMessage(101)
    incoming = _to_incoming(message, channel_id=777000)
    repository = SqlAlchemyRawMessageRepository(migrated_session_factory)
    result = RawMessageIngestionService(repository).ingest(
        incoming.to_raw_message(), incoming.source_payload
    )
    assert result.stored_message.source_payload == message.to_dict()


@pytest.mark.asyncio
async def test_session_filename_permissions_and_secret_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = TelethonUserSessionClient(
        api_id=1, api_hash="test", session_path=tmp_path / "session", phone_number=None
    )
    built = client._build_client()
    filename = tmp_path / "session.session"
    assert filename.exists()
    assert os.stat(filename).st_mode & 0o777 == 0o600
    assert not (tmp_path / "session").exists()
    await built.disconnect()

    monkeypatch.setattr("getpass.getpass", lambda prompt: "synthetic-password")
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("password echoed"))
    assert await _prompt_secret("Password: ") == "synthetic-password"
