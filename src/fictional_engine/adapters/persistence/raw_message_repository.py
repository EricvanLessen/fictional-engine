from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from fictional_engine.adapters.persistence.models import (
    PendingTelegramProcessingRecord,
    RawTelegramMessageRecord,
)
from fictional_engine.application.ingestion import IngestionResult
from fictional_engine.domain.raw_messages import RawTelegramMessage, StoredRawTelegramMessage


class SqlAlchemyRawMessageRepository:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def ingest_message(
        self, raw_message: RawTelegramMessage, source_payload: dict[str, Any]
    ) -> IngestionResult:
        return self._ingest_message(raw_message, source_payload, live=False)

    def ingest_live_message(
        self, raw_message: RawTelegramMessage, source_payload: dict[str, Any]
    ) -> IngestionResult:
        return self._ingest_message(raw_message, source_payload, live=True)

    def _ingest_message(
        self, raw_message: RawTelegramMessage, source_payload: dict[str, Any], *, live: bool
    ) -> IngestionResult:
        with self._session_factory() as session:
            existing = self._find_existing(session, raw_message)
            if existing is not None:
                if live:
                    self._ensure_live_processing(session, existing)
                    try:
                        session.commit()
                    except IntegrityError:
                        session.rollback()
                        if not self._has_live_processing(session, existing.id):
                            raise
                return IngestionResult(stored_message=_to_domain(existing), inserted=False)

            latest = self._find_latest_version(
                session, raw_message.channel_id, raw_message.message_id
            )
            record = RawTelegramMessageRecord(
                id=str(uuid4()),
                channel_id=raw_message.channel_id,
                message_id=raw_message.message_id,
                version=1 if latest is None else latest.version + 1,
                previous_version_id=None if latest is None else latest.id,
                message_date=raw_message.message_date,
                edit_date=raw_message.edit_date,
                occurrence_timestamp=raw_message.occurrence_timestamp,
                sender_name=raw_message.sender_name,
                channel_title=raw_message.channel_title,
                text=raw_message.text,
                caption=raw_message.caption,
                media_metadata=raw_message.media_metadata,
                telegram_metadata=raw_message.telegram_metadata,
                source_payload=source_payload,
                content_hash=raw_message.content_hash,
                deduplication_key=raw_message.deduplication_key,
            )
            session.add(record)
            if live:
                session.add(
                    PendingTelegramProcessingRecord(
                        raw_message_id=record.id, channel_id=record.channel_id
                    )
                )

            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                existing = self._find_existing(session, raw_message)
                if existing is None:
                    raise
                if live:
                    self._ensure_live_processing(session, existing)
                    try:
                        session.commit()
                    except IntegrityError:
                        session.rollback()
                        if not self._has_live_processing(session, existing.id):
                            raise
                return IngestionResult(stored_message=_to_domain(existing), inserted=False)

            return IngestionResult(stored_message=_to_domain(record), inserted=True)

    @staticmethod
    def _has_live_processing(session: Session, raw_message_id: str) -> bool:
        return session.scalar(
            select(PendingTelegramProcessingRecord.sequence).where(
                PendingTelegramProcessingRecord.raw_message_id == raw_message_id
            )
        ) is not None

    def _ensure_live_processing(self, session: Session, record: RawTelegramMessageRecord) -> None:
        if not self._has_live_processing(session, record.id):
            session.add(
                PendingTelegramProcessingRecord(
                    raw_message_id=record.id, channel_id=record.channel_id
                )
            )

    def list_pending_live_messages(self, channel_id: int) -> list[StoredRawTelegramMessage]:
        with self._session_factory() as session:
            statement = (
                select(PendingTelegramProcessingRecord, RawTelegramMessageRecord)
                .outerjoin(
                    RawTelegramMessageRecord,
                    PendingTelegramProcessingRecord.raw_message_id == RawTelegramMessageRecord.id,
                )
                .where(
                    PendingTelegramProcessingRecord.channel_id == channel_id,
                    PendingTelegramProcessingRecord.completed_at.is_(None),
                )
                .order_by(PendingTelegramProcessingRecord.sequence)
            )
            result = []
            for pending, record in session.execute(statement):
                if record is None or record.channel_id != pending.channel_id:
                    raise RuntimeError(
                        "pending Telegram processing references an invalid raw version"
                    )
                result.append(_to_domain(record))
            return result

    def complete_live_message(self, raw_message_id: str, channel_id: int) -> None:
        with self._session_factory() as session:
            record = session.scalar(
                select(PendingTelegramProcessingRecord).where(
                    PendingTelegramProcessingRecord.raw_message_id == raw_message_id,
                    PendingTelegramProcessingRecord.channel_id == channel_id,
                )
            )
            if record is None:
                raise RuntimeError("missing Telegram processing record")
            if record.completed_at is None:
                record.completed_at = datetime.now(UTC)
                session.commit()

    def list_messages(self) -> list[StoredRawTelegramMessage]:
        with self._session_factory() as session:
            statement = select(RawTelegramMessageRecord).order_by(
                RawTelegramMessageRecord.occurrence_timestamp,
                RawTelegramMessageRecord.channel_id,
                RawTelegramMessageRecord.message_id,
                RawTelegramMessageRecord.version,
            )
            return [_to_domain(record) for record in session.scalars(statement)]

    def list_message_versions(
        self, channel_id: int, message_id: int
    ) -> list[StoredRawTelegramMessage]:
        with self._session_factory() as session:
            statement = (
                select(RawTelegramMessageRecord)
                .where(
                    RawTelegramMessageRecord.channel_id == channel_id,
                    RawTelegramMessageRecord.message_id == message_id,
                )
                .order_by(RawTelegramMessageRecord.version)
            )
            return [_to_domain(record) for record in session.scalars(statement)]

    @staticmethod
    def _find_existing(
        session: Session, raw_message: RawTelegramMessage
    ) -> RawTelegramMessageRecord | None:
        statement = select(RawTelegramMessageRecord).where(
            RawTelegramMessageRecord.channel_id == raw_message.channel_id,
            RawTelegramMessageRecord.message_id == raw_message.message_id,
            RawTelegramMessageRecord.deduplication_key == raw_message.deduplication_key,
        )
        return session.scalar(statement)

    @staticmethod
    def _find_latest_version(
        session: Session, channel_id: int, message_id: int
    ) -> RawTelegramMessageRecord | None:
        statement = (
            select(RawTelegramMessageRecord)
            .where(
                RawTelegramMessageRecord.channel_id == channel_id,
                RawTelegramMessageRecord.message_id == message_id,
            )
            .order_by(RawTelegramMessageRecord.version.desc())
            .limit(1)
        )
        return session.scalar(statement)


def _to_domain(record: RawTelegramMessageRecord) -> StoredRawTelegramMessage:
    return StoredRawTelegramMessage(
        id=record.id,
        channel_id=record.channel_id,
        message_id=record.message_id,
        version=record.version,
        previous_version_id=record.previous_version_id,
        message_date=record.message_date,
        edit_date=record.edit_date,
        occurrence_timestamp=record.occurrence_timestamp,
        sender_name=record.sender_name,
        channel_title=record.channel_title,
        text=record.text,
        caption=record.caption,
        media_metadata=record.media_metadata,
        telegram_metadata=record.telegram_metadata,
        source_payload=record.source_payload,
        content_hash=record.content_hash,
        deduplication_key=record.deduplication_key,
    )
