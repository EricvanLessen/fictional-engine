from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from io import StringIO
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from fictional_engine.adapters.persistence.database import build_session_factory
from fictional_engine.adapters.persistence.raw_message_repository import (
    SqlAlchemyRawMessageRepository,
)
from fictional_engine.adapters.persistence.telegram_position_repository import (
    SqlAlchemyTelegramPositionRepository,
)
from fictional_engine.adapters.persistence.trading_state_repository import (
    SqlAlchemyTradingStateRepository,
)
from fictional_engine.adapters.telegram.mtproto_adapter import (
    ReadOnlyTelegramMtprotoAdapter,
    TelegramReconnectableError,
)
from fictional_engine.application.ingestion import RawMessageIngestionService
from fictional_engine.application.parsing import DeterministicMessageParser
from fictional_engine.application.telegram_runtime import (
    TelegramChannelPosition,
    TelegramIncomingMessage,
    TelegramRealtimeProcessingService,
)
from fictional_engine.domain.state import OutboxCommandState
from fictional_engine.observability.json_logging import JsonFormatter

INITIAL_ORDERS_TEXT = """Instrument: US30

Cronos Markets data:
SELL STOP
Entry: 52547.00
SL: 52832.00
TP: 52413.00

BUY STOP
Entry: 52829.00
SL: 52544.00
TP: 52963.00"""

EDITED_ORDERS_TEXT = """Instrument: US30

Cronos Markets data:
SELL STOP
Entry: 52540.00
SL: 52832.00
TP: 52413.00

BUY STOP
Entry: 52829.00
SL: 52544.00
TP: 52963.00"""


class StubUpdateSource:
    def __init__(self, messages: list[TelegramIncomingMessage]) -> None:
        self._messages = messages
        self.after_position_calls: list[TelegramChannelPosition | None] = []

    async def iter_messages(
        self,
        *,
        channel_id: int,
        after_position: TelegramChannelPosition | None,
    ) -> AsyncIterator[TelegramIncomingMessage]:
        self.after_position_calls.append(after_position)
        for message in self._messages:
            yield message


class StubMtprotoClient:
    def __init__(self, messages: list[TelegramIncomingMessage]) -> None:
        self._messages = messages
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.iter_calls = 0
        self.after_positions: list[TelegramChannelPosition | None] = []
        self.catchup_limits: list[int] = []

    async def connect(self) -> None:
        self.connect_calls += 1

    async def disconnect(self) -> None:
        self.disconnect_calls += 1

    async def iter_channel_messages(
        self,
        *,
        channel_id: int,
        after_position: TelegramChannelPosition | None,
        catchup_limit: int,
    ) -> AsyncIterator[TelegramIncomingMessage]:
        self.iter_calls += 1
        self.after_positions.append(after_position)
        self.catchup_limits.append(catchup_limit)

        if self.iter_calls == 1:
            raise TelegramReconnectableError("flood wait", retry_after_seconds=0.01)

        for message in self._messages:
            yield message


class CountingStateRepository:
    def __init__(self, inner: SqlAlchemyTradingStateRepository) -> None:
        self._inner = inner
        self.apply_calls = 0
        self.message_ids: list[int] = []

    def apply_parsed_message(self, parsed_message: Any, source: Any) -> Any:
        self.apply_calls += 1
        self.message_ids.append(parsed_message.source.message_id)
        return self._inner.apply_parsed_message(parsed_message, source)


def _incoming(
    *,
    channel_id: int,
    message_id: int,
    message_date: datetime,
    text: str,
    edit_date: datetime | None = None,
) -> TelegramIncomingMessage:
    return TelegramIncomingMessage(
        channel_id=channel_id,
        message_id=message_id,
        message_date=message_date,
        edit_date=edit_date,
        sender_name="Trading Busters",
        channel_title="Trading Busters Signals",
        text=text,
        caption=None,
        media_metadata={},
        telegram_metadata={"transport": "mtproto"},
        source_payload={"message_id": message_id, "channel_id": channel_id},
    )


@pytest.mark.asyncio
async def test_realtime_processing_filters_channel_and_handles_versions(
    migrated_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("network access is forbidden in adapter tests")

    monkeypatch.setattr(socket, "create_connection", fail_network)
    monkeypatch.setattr(socket.socket, "connect", fail_network)

    raw_repository = SqlAlchemyRawMessageRepository(migrated_session_factory)
    position_repository = SqlAlchemyTelegramPositionRepository(migrated_session_factory)
    state_repository = CountingStateRepository(
        SqlAlchemyTradingStateRepository(migrated_session_factory)
    )

    service = TelegramRealtimeProcessingService(
        RawMessageIngestionService(raw_repository),
        DeterministicMessageParser(preferred_provider="Cronos Markets"),
        state_repository,
        position_repository,
        logger=logging.getLogger("fictional_engine.telegram.test"),
    )

    t0 = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
    source_one = StubUpdateSource(
        [
            _incoming(channel_id=777000, message_id=100, message_date=t0, text=INITIAL_ORDERS_TEXT),
            _incoming(channel_id=777000, message_id=100, message_date=t0, text=INITIAL_ORDERS_TEXT),
            _incoming(channel_id=123456, message_id=200, message_date=t0, text=INITIAL_ORDERS_TEXT),
            _incoming(
                channel_id=777000,
                message_id=100,
                message_date=t0,
                edit_date=datetime(2026, 9, 14, 10, 5, tzinfo=UTC),
                text=EDITED_ORDERS_TEXT,
            ),
            _incoming(
                channel_id=777000,
                message_id=101,
                message_date=datetime(2026, 9, 14, 10, 6, tzinfo=UTC),
                text="Delete the order.",
            ),
        ]
    )

    summary_one = await service.process_source(source_one, channel_id=777000)

    assert summary_one.received == 4
    assert summary_one.inserted == 3
    assert summary_one.duplicates == 1
    assert state_repository.apply_calls == 4
    assert state_repository.message_ids == [100, 100, 100, 101]

    versions = raw_repository.list_message_versions(777000, 100)
    assert [item.version for item in versions] == [1, 2]

    position = position_repository.get_position(777000)
    assert position is not None
    assert position.last_message_id == 101


@pytest.mark.asyncio
async def test_realtime_processing_restart_catchup_is_idempotent(
    migrated_session_factory: sessionmaker[Session],
) -> None:
    raw_repository = SqlAlchemyRawMessageRepository(migrated_session_factory)
    position_repository = SqlAlchemyTelegramPositionRepository(migrated_session_factory)
    state_repository = CountingStateRepository(
        SqlAlchemyTradingStateRepository(migrated_session_factory)
    )
    service = TelegramRealtimeProcessingService(
        RawMessageIngestionService(raw_repository),
        DeterministicMessageParser(preferred_provider="Cronos Markets"),
        state_repository,
        position_repository,
    )

    first_source = StubUpdateSource(
        [
            _incoming(
                channel_id=777000,
                message_id=101,
                message_date=datetime(2026, 9, 14, 10, 6, tzinfo=UTC),
                text="Delete the order.",
            )
        ]
    )
    await service.process_source(first_source, channel_id=777000)

    second_source = StubUpdateSource(
        [
            _incoming(
                channel_id=777000,
                message_id=101,
                message_date=datetime(2026, 9, 14, 10, 6, tzinfo=UTC),
                text="Delete the order.",
            ),
            _incoming(
                channel_id=777000,
                message_id=102,
                message_date=datetime(2026, 9, 14, 10, 7, tzinfo=UTC),
                text="Today we have bank holiday in USA. We will not trade today.",
            ),
        ]
    )

    summary_two = await service.process_source(second_source, channel_id=777000)

    assert second_source.after_position_calls[0] is not None
    assert second_source.after_position_calls[0].last_message_id == 101
    assert summary_two.inserted == 1
    assert summary_two.duplicates == 1


@pytest.mark.asyncio
async def test_restart_after_state_failure_reprocesses_raw_version_once(
    migrated_session_factory: sessionmaker[Session],
) -> None:
    raw = SqlAlchemyRawMessageRepository(migrated_session_factory)
    positions = SqlAlchemyTelegramPositionRepository(migrated_session_factory)
    state = SqlAlchemyTradingStateRepository(migrated_session_factory)
    update = _incoming(
        channel_id=777000,
        message_id=500,
        message_date=datetime(2026, 9, 14, 10, 0, tzinfo=UTC),
        text=INITIAL_ORDERS_TEXT,
    )

    class FailingState:
        def apply_parsed_message(self, parsed_message: Any, source: Any) -> Any:
            raise RuntimeError("injected failure")

    failed = TelegramRealtimeProcessingService(
        RawMessageIngestionService(raw),
        DeterministicMessageParser(preferred_provider="Cronos Markets"),
        FailingState(),
        positions,
    )
    with pytest.raises(RuntimeError, match="injected failure"):
        await failed.process_source(StubUpdateSource([update]), channel_id=777000)
    assert len(raw.list_message_versions(777000, 500)) == 1
    assert positions.get_position(777000) is None

    restarted = TelegramRealtimeProcessingService(
        RawMessageIngestionService(SqlAlchemyRawMessageRepository(migrated_session_factory)),
        DeterministicMessageParser(preferred_provider="Cronos Markets"),
        SqlAlchemyTradingStateRepository(migrated_session_factory),
        SqlAlchemyTelegramPositionRepository(migrated_session_factory),
    )
    await restarted.process_source(StubUpdateSource([update, update]), channel_id=777000)
    assert len(raw.list_message_versions(777000, 500)) == 1
    assert len(state.list_orders()) == 2
    assert len(state.list_outbox_commands()) == 2
    position = positions.get_position(777000)
    assert position is not None and position.last_message_id == 500


@pytest.mark.asyncio
@pytest.mark.parametrize("crash_point", ["before_state", "after_state", "before_completion"])
async def test_old_edit_recovers_without_redelivery(
    sqlite_database_url: str,
    migrated_session_factory: sessionmaker[Session],
    crash_point: str,
) -> None:
    raw = SqlAlchemyRawMessageRepository(migrated_session_factory)
    positions = SqlAlchemyTelegramPositionRepository(migrated_session_factory)
    state = SqlAlchemyTradingStateRepository(migrated_session_factory)
    t0 = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
    initial = _incoming(channel_id=777000, message_id=80, message_date=t0, text="discount code")
    newest = _incoming(channel_id=777000, message_id=140, message_date=t0, text="discount code")
    edit = _incoming(
        channel_id=777000,
        message_id=80,
        message_date=t0,
        edit_date=datetime(2026, 9, 14, 10, 5, tzinfo=UTC),
        text=INITIAL_ORDERS_TEXT,
    )

    def service(
        factory: sessionmaker[Session], state_repo: Any
    ) -> TelegramRealtimeProcessingService:
        return TelegramRealtimeProcessingService(
            RawMessageIngestionService(SqlAlchemyRawMessageRepository(factory)),
            DeterministicMessageParser(preferred_provider="Cronos Markets"),
            state_repo,
            SqlAlchemyTelegramPositionRepository(factory),
        )

    await service(migrated_session_factory, state).process_source(
        StubUpdateSource([initial, newest]), channel_id=777000
    )
    position = positions.get_position(777000)
    assert position is not None and position.last_message_id == 140

    class CrashState:
        def apply_parsed_message(self, parsed_message: Any, source: Any) -> Any:
            if crash_point == "after_state":
                state.apply_parsed_message(parsed_message, source)
            raise RuntimeError("injected crash")

    class CrashCompletionRepository(SqlAlchemyRawMessageRepository):
        def complete_live_message(self, raw_message_id: str, channel_id: int) -> None:
            raise RuntimeError("injected crash")

    failed = (
        TelegramRealtimeProcessingService(
            RawMessageIngestionService(CrashCompletionRepository(migrated_session_factory)),
            DeterministicMessageParser(preferred_provider="Cronos Markets"),
            state,
            positions,
        )
        if crash_point == "before_completion"
        else service(migrated_session_factory, CrashState())
    )
    with pytest.raises(RuntimeError, match="injected crash"):
        await failed.process_source(StubUpdateSource([edit]), channel_id=777000)
    versions = raw.list_message_versions(777000, 80)
    assert len(versions) == 2
    assert [item.id for item in raw.list_pending_live_messages(777000)] == [versions[1].id]
    assert len(state.list_outbox_commands()) == (0 if crash_point == "before_state" else 2)

    restarted_factory = build_session_factory(sqlite_database_url)
    restarted_state = SqlAlchemyTradingStateRepository(restarted_factory)
    restarted = service(restarted_factory, restarted_state)
    source = StubUpdateSource([])
    await restarted.process_source(source, channel_id=777000)
    assert source.after_position_calls[0] is not None
    assert source.after_position_calls[0].last_message_id == 140
    assert len(restarted_state.list_orders()) == 2
    commands = restarted_state.list_outbox_commands()
    assert len(commands) == 2
    assert raw.list_pending_live_messages(777000) == []
    assert [event.version for event in restarted_state.list_processed_events()] == [2, 2]

    await service(build_session_factory(sqlite_database_url), restarted_state).process_source(
        StubUpdateSource([]), channel_id=777000
    )
    assert [command.id for command in restarted_state.list_outbox_commands()] == [
        command.id for command in commands
    ]
    position = positions.get_position(777000)
    assert position is not None and position.last_message_id == 140


@pytest.mark.asyncio
async def test_pending_recovery_is_ordered_scoped_and_fails_closed(
    migrated_session_factory: sessionmaker[Session],
) -> None:
    raw = SqlAlchemyRawMessageRepository(migrated_session_factory)
    t0 = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
    updates = [
        _incoming(channel_id=777000, message_id=80, message_date=t0, text="discount code"),
        _incoming(channel_id=123456, message_id=1, message_date=t0, text="hello"),
        _incoming(channel_id=777000, message_id=70, message_date=t0, text="Delete the order."),
    ]
    for update in updates:
        raw.ingest_live_message(update.to_raw_message(), update.source_payload)
    # Historical/replay ingestion does not opt into live recovery.
    historical = _incoming(channel_id=777000, message_id=60, message_date=t0, text="hello")
    raw.ingest_message(historical.to_raw_message(), historical.source_payload)

    class FailingState:
        def apply_parsed_message(self, parsed_message: Any, source: Any) -> Any:
            raise RuntimeError("cannot apply pending")

    source = StubUpdateSource([])
    positions = SqlAlchemyTelegramPositionRepository(migrated_session_factory)
    failed = TelegramRealtimeProcessingService(
        RawMessageIngestionService(raw),
        DeterministicMessageParser(preferred_provider="Cronos Markets"),
        FailingState(),
        positions,
    )
    with pytest.raises(RuntimeError, match="cannot apply pending"):
        await failed.process_source(source, channel_id=777000)
    assert source.after_position_calls == []
    assert [item.message_id for item in raw.list_pending_live_messages(777000)] == [80, 70]
    assert positions.get_position(777000) is None

    state = CountingStateRepository(SqlAlchemyTradingStateRepository(migrated_session_factory))
    restarted = TelegramRealtimeProcessingService(
        RawMessageIngestionService(raw),
        DeterministicMessageParser(preferred_provider="Cronos Markets"),
        state,
        positions,
    )
    await restarted.process_source(source, channel_id=777000)
    assert state.message_ids == [80, 70]
    assert raw.list_pending_live_messages(777000) == []
    assert [item.message_id for item in raw.list_pending_live_messages(123456)] == [1]
    assert len(state._inner.list_manual_reviews()) == 1
    assert state._inner.list_outbox_commands() == []
    await restarted.process_source(StubUpdateSource([]), channel_id=777000)
    assert state.message_ids == [80, 70]


@pytest.mark.asyncio
async def test_recovery_does_not_skip_catchup_after_another_restart(
    migrated_session_factory: sessionmaker[Session],
) -> None:
    raw = SqlAlchemyRawMessageRepository(migrated_session_factory)
    positions = SqlAlchemyTelegramPositionRepository(migrated_session_factory)
    state = SqlAlchemyTradingStateRepository(migrated_session_factory)
    t0 = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
    positions.advance_position(channel_id=777000, message_id=100, occurrence_timestamp=t0)
    high = _incoming(channel_id=777000, message_id=200, message_date=t0, text="discount code")
    raw.ingest_live_message(high.to_raw_message(), high.source_payload)

    class InterruptedSource:
        async def iter_messages(
            self, *, channel_id: int, after_position: TelegramChannelPosition | None
        ) -> AsyncIterator[TelegramIncomingMessage]:
            assert after_position is not None and after_position.last_message_id == 100
            if channel_id == 777000:
                raise RuntimeError("interrupted before catch-up")
            yield high

    def service() -> TelegramRealtimeProcessingService:
        return TelegramRealtimeProcessingService(
            RawMessageIngestionService(raw),
            DeterministicMessageParser(preferred_provider="Cronos Markets"),
            state,
            positions,
        )

    with pytest.raises(RuntimeError, match="interrupted before catch-up"):
        await service().process_source(InterruptedSource(), channel_id=777000)
    assert raw.list_pending_live_messages(777000) == []
    position = positions.get_position(777000)
    assert position is not None and position.last_message_id == 100

    older = _incoming(channel_id=777000, message_id=101, message_date=t0, text="discount code")
    source = StubUpdateSource([older])
    await service().process_source(source, channel_id=777000)
    assert source.after_position_calls[0] is not None
    assert source.after_position_calls[0].last_message_id == 100
    assert len(raw.list_message_versions(777000, 101)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("unauthorized"), ValueError("invalid")])
async def test_fatal_errors_are_not_retried(error: Exception) -> None:
    class FatalClient(StubMtprotoClient):
        async def connect(self) -> None:
            self.connect_calls += 1
            raise error

    client = FatalClient([])
    adapter = ReadOnlyTelegramMtprotoAdapter(client, catchup_limit=20)
    with pytest.raises(type(error)):
        async for _ in adapter.iter_messages(channel_id=777000, after_position=None):
            pass
    assert client.connect_calls == 1


@pytest.mark.asyncio
async def test_mtproto_adapter_reconnects_with_floodwait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 9, 14, 11, 0, tzinfo=UTC)
    client = StubMtprotoClient(
        [_incoming(channel_id=777000, message_id=700, message_date=t0, text=INITIAL_ORDERS_TEXT)]
    )
    adapter = ReadOnlyTelegramMtprotoAdapter(client, catchup_limit=50)

    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    messages = [
        message
        async for message in adapter.iter_messages(channel_id=777000, after_position=None)
    ]

    assert len(messages) == 1
    assert client.connect_calls == 2
    assert client.disconnect_calls >= 2
    assert client.after_positions[0] is None
    assert client.catchup_limits == [50, 50]
    assert sleep_calls == [0.01]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "disconnect_error",
    [ConnectionError("synthetic disconnect"), asyncio.IncompleteReadError(b"", 1)],
)
async def test_reconnect_catches_up_from_latest_message_id_after_old_edit(
    monkeypatch: pytest.MonkeyPatch,
    disconnect_error: Exception,
) -> None:
    t0 = datetime(2026, 9, 14, 11, 0, tzinfo=UTC)
    newest = _incoming(channel_id=777000, message_id=700, message_date=t0, text="hello")
    old_edit = _incoming(
        channel_id=777000,
        message_id=650,
        message_date=t0,
        edit_date=datetime(2026, 9, 14, 11, 1, tzinfo=UTC),
        text="edited",
    )

    class ReconnectingClient(StubMtprotoClient):
        async def iter_channel_messages(
            self,
            *,
            channel_id: int,
            after_position: TelegramChannelPosition | None,
            catchup_limit: int,
        ) -> AsyncIterator[TelegramIncomingMessage]:
            self.after_positions.append(after_position)
            if len(self.after_positions) == 1:
                yield newest
                yield old_edit
                raise disconnect_error
            yield newest

    async def no_wait(seconds: float) -> None:
        pass

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    client = ReconnectingClient([])
    adapter = ReadOnlyTelegramMtprotoAdapter(client, catchup_limit=50)
    messages = [
        item async for item in adapter.iter_messages(channel_id=777000, after_position=None)
    ]
    assert [item.message_id for item in messages] == [700, 650, 700]
    assert client.after_positions[1] is not None
    assert client.after_positions[1].last_message_id == 700


@pytest.mark.asyncio
async def test_logging_is_redacted_and_structured(
    migrated_session_factory: sessionmaker[Session],
) -> None:
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())

    logger = logging.getLogger("fictional_engine.telegram.logtest")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel("INFO")

    raw_repository = SqlAlchemyRawMessageRepository(migrated_session_factory)
    position_repository = SqlAlchemyTelegramPositionRepository(migrated_session_factory)
    state_repository = SqlAlchemyTradingStateRepository(migrated_session_factory)

    service = TelegramRealtimeProcessingService(
        RawMessageIngestionService(raw_repository),
        DeterministicMessageParser(preferred_provider="Cronos Markets"),
        state_repository,
        position_repository,
        logger=logger,
    )

    source = StubUpdateSource(
        [
            TelegramIncomingMessage(
                channel_id=777000,
                message_id=810,
                message_date=datetime(2026, 9, 14, 12, 0, tzinfo=UTC),
                edit_date=None,
                sender_name="Trading Busters",
                channel_title="Trading Busters Signals",
                text=INITIAL_ORDERS_TEXT,
                caption=None,
                media_metadata={},
                telegram_metadata={"session_token": "VERY_SECRET_SESSION"},
                source_payload={"api_hash": "TOP_SECRET_HASH"},
            )
        ]
    )

    await service.process_source(source, channel_id=777000)

    logs = stream.getvalue()
    assert "telegram.catchup_started" in logs
    assert "telegram.message_received" in logs
    assert "ingestion.inserted" in logs
    assert "parser.completed" in logs
    assert "state.applied" in logs
    assert "outbox.created" in logs
    assert "telegram.catchup_completed" in logs
    assert "TOP_SECRET_HASH" not in logs
    assert "VERY_SECRET_SESSION" not in logs
    assert "Entry: 52547.00" not in logs


def test_cancel_order_state_tracks_broker_outcome(
    migrated_session_factory: sessionmaker[Session],
) -> None:
    raw_repository = SqlAlchemyRawMessageRepository(migrated_session_factory)
    position_repository = SqlAlchemyTelegramPositionRepository(migrated_session_factory)
    state_repository = SqlAlchemyTradingStateRepository(migrated_session_factory)
    service = TelegramRealtimeProcessingService(
        RawMessageIngestionService(raw_repository),
        DeterministicMessageParser(preferred_provider="Cronos Markets"),
        state_repository,
        position_repository,
    )

    async def run_flow() -> None:
        source = StubUpdateSource(
            [
                _incoming(
                    channel_id=777000,
                    message_id=900,
                    message_date=datetime(2026, 9, 14, 13, 0, tzinfo=UTC),
                    text=INITIAL_ORDERS_TEXT,
                ),
                _incoming(
                    channel_id=777000,
                    message_id=901,
                    message_date=datetime(2026, 9, 14, 13, 5, tzinfo=UTC),
                    text="Delete the buy stop order.",
                ),
            ]
        )
        await service.process_source(source, channel_id=777000)

    asyncio.run(run_flow())

    commands = state_repository.list_outbox_commands()
    cancel_command = next(
        command
        for command in commands
        if command.command_type.value == "CANCEL_PENDING_ORDER"
    )
    order_id = cancel_command.order_id
    assert order_id is not None

    state_repository.update_outbox_command_state(cancel_command.id, OutboxCommandState.UNKNOWN)
    unknown_state = next(
        order for order in state_repository.list_orders() if order.id == order_id
    ).state.value
    assert unknown_state == "CANCEL_UNKNOWN"

    state_repository.update_outbox_command_state(cancel_command.id, OutboxCommandState.FAILED)
    failed_state = next(
        order for order in state_repository.list_orders() if order.id == order_id
    ).state.value
    assert failed_state == "CANCEL_FAILED"

    state_repository.update_outbox_command_state(cancel_command.id, OutboxCommandState.SUCCEEDED)
    succeeded_state = next(
        order for order in state_repository.list_orders() if order.id == order_id
    ).state.value
    assert succeeded_state == "CANCELLED"
