"""Очередь голосовых сообщений (озвучка ответов веб-чата; миграция 0010).

Модель `VoiceMessage` и общий контракт `VoiceMessageStore`: PostgreSQL в
продакшене (`PostgresVoiceMessageStore`) и память в тестах
(`InMemoryVoiceMessageStore`). Сообщение создаётся в статусе `pending` с
`next_attempt_at = now`; due-выборка — только `pending` с
`next_attempt_at <= now` в порядке `(next_attempt_at, created_at, id)`.
Терминальные статусы (`sent`/`failed`/`cancelled`) не перезаписываются, а
`mark_*` возвращают True только при фактическом переходе из `pending`.
`cleanup` удаляет только терминальные записи старше retention: `pending`
не удаляются молча — их разбирает воркер по max age/retry.
Сбои БД — `DatabaseError` из `db.py`; `failure` в InMemory имитирует сбой.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

import asyncpg

from ai_house.db import Database, DatabaseError, db_operation
from ai_house.notification_events import (
    InMemoryNotificationEventStore,
    insert_notification_event,
)

VoiceMessageStatus = Literal["pending", "sent", "failed", "cancelled"]


@dataclass(frozen=True)
class VoiceMessage:
    """Голосовое сообщение из очереди `voice_messages`."""

    id: uuid.UUID
    source: str
    text: str
    status: VoiceMessageStatus
    attempts: int
    next_attempt_at: datetime
    last_error: str | None
    created_at: datetime
    sent_at: datetime | None


class VoiceMessageStore(Protocol):
    """Хранилище голосовых сообщений (PostgreSQL в продакшене, память в тестах)."""

    async def enqueue(self, source: str, text: str, now: datetime) -> VoiceMessage: ...
    async def due_messages(self, now: datetime, limit: int = 50) -> list[VoiceMessage]: ...
    async def mark_message_sent(self, message_id: uuid.UUID, now: datetime) -> bool: ...
    async def mark_message_retry(
        self,
        message_id: uuid.UUID,
        attempts: int,
        next_attempt_at: datetime,
        error: str,
    ) -> bool: ...
    async def mark_message_failed(
        self, message_id: uuid.UUID, error: str, attempts: int
    ) -> bool: ...
    async def mark_message_cancelled(self, message_id: uuid.UUID, error: str) -> bool: ...
    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int: ...


def _normalize_dt(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


_VOICE_MESSAGE_COLUMNS = (
    "id, source, text, status, attempts, next_attempt_at, last_error, created_at, sent_at"
)
_INSERT_VOICE_MESSAGE_SQL = f"""
INSERT INTO voice_messages (id, source, text, next_attempt_at, created_at)
VALUES ($1, $2, $3, $4, $4)
RETURNING {_VOICE_MESSAGE_COLUMNS}
"""
_DUE_VOICE_MESSAGES_SQL = f"""
SELECT {_VOICE_MESSAGE_COLUMNS} FROM voice_messages
WHERE status = 'pending' AND next_attempt_at <= $1
ORDER BY next_attempt_at, created_at, id
LIMIT $2
"""
_MARK_VOICE_MESSAGE_SENT_SQL = """
UPDATE voice_messages
SET status = 'sent', sent_at = $2, last_error = NULL
WHERE id = $1 AND status = 'pending'
RETURNING text, created_at
"""
_MARK_VOICE_MESSAGE_RETRY_SQL = """
UPDATE voice_messages
SET attempts = $2, next_attempt_at = $3, last_error = $4
WHERE id = $1 AND status = 'pending'
"""
_MARK_VOICE_MESSAGE_FAILED_SQL = """
UPDATE voice_messages
SET status = 'failed', last_error = $2, attempts = $3
WHERE id = $1 AND status = 'pending'
"""
_MARK_VOICE_MESSAGE_CANCELLED_SQL = """
UPDATE voice_messages
SET status = 'cancelled', last_error = $2
WHERE id = $1 AND status = 'pending'
"""
# Удаляются только терминальные записи: pending разбирает воркер
# (max age/retry), молчаливое удаление pending недопустимо.
_CLEANUP_VOICE_MESSAGES_SQL = (
    "DELETE FROM voice_messages "
    "WHERE status IN ('sent', 'failed', 'cancelled') "
    "AND created_at < COALESCE($2::timestamptz, now() - make_interval(days => $1))"
)


def _rowcount(status: str) -> int:
    try:
        return int(status.rsplit(" ", 1)[1])
    except (IndexError, ValueError):
        return 0


def _row_to_message(row: asyncpg.Record) -> VoiceMessage:
    return VoiceMessage(
        id=row["id"],
        source=row["source"],
        text=row["text"],
        status=row["status"],
        attempts=int(row["attempts"]),
        next_attempt_at=row["next_attempt_at"],
        last_error=row["last_error"],
        created_at=row["created_at"],
        sent_at=row["sent_at"],
    )


class PostgresVoiceMessageStore:
    """Хранилище голосовых сообщений в PostgreSQL (миграция 0010)."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def enqueue(self, source: str, text: str, now: datetime) -> VoiceMessage:
        message_id = uuid.uuid4()
        when = _normalize_dt(now)
        async with db_operation("постановка голосового сообщения в очередь"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(_INSERT_VOICE_MESSAGE_SQL, message_id, source, text, when)
        if row is None:  # pragma: no cover - INSERT RETURNING всегда возвращает строку
            raise DatabaseError("голосовое сообщение не найдено после создания")
        return _row_to_message(row)

    async def due_messages(self, now: datetime, limit: int = 50) -> list[VoiceMessage]:
        async with db_operation("выборка голосовых сообщений"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(_DUE_VOICE_MESSAGES_SQL, _normalize_dt(now), limit)
        return [_row_to_message(row) for row in rows]

    async def mark_message_sent(self, message_id: uuid.UUID, now: datetime) -> bool:
        when = _normalize_dt(now)
        async with db_operation("отметка голосового сообщения sent"):
            pool = await self._database.get_pool()
            async with pool.acquire() as connection:
                async with connection.transaction():
                    row = await connection.fetchrow(_MARK_VOICE_MESSAGE_SENT_SQL, message_id, when)
                    if row is None:
                        return False
                    await insert_notification_event(
                        connection,
                        dedup_key=f"chat_voice:{message_id}",
                        source="chat_voice",
                        channel="voice",
                        text=row["text"],
                        camera=None,
                        zone=None,
                        label=None,
                        media_kind=None,
                        occurred_at=row["created_at"],
                        delivered_at=when,
                    )
        return True

    async def mark_message_retry(
        self,
        message_id: uuid.UUID,
        attempts: int,
        next_attempt_at: datetime,
        error: str,
    ) -> bool:
        async with db_operation("перенос голосового сообщения (retry)"):
            pool = await self._database.get_pool()
            status = await pool.execute(
                _MARK_VOICE_MESSAGE_RETRY_SQL,
                message_id,
                attempts,
                _normalize_dt(next_attempt_at),
                error,
            )
        return _rowcount(status) > 0

    async def mark_message_failed(self, message_id: uuid.UUID, error: str, attempts: int) -> bool:
        async with db_operation("отметка голосового сообщения failed"):
            pool = await self._database.get_pool()
            status = await pool.execute(_MARK_VOICE_MESSAGE_FAILED_SQL, message_id, error, attempts)
        return _rowcount(status) > 0

    async def mark_message_cancelled(self, message_id: uuid.UUID, error: str) -> bool:
        async with db_operation("отмена голосового сообщения"):
            pool = await self._database.get_pool()
            status = await pool.execute(_MARK_VOICE_MESSAGE_CANCELLED_SQL, message_id, error)
        return _rowcount(status) > 0

    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int:
        if retention_days < 1:
            raise ValueError("retention_days должен быть положительным")
        normalized_now = None if now is None else _normalize_dt(now)
        async with db_operation("очистка старых голосовых сообщений"):
            pool = await self._database.get_pool()
            status = await pool.execute(_CLEANUP_VOICE_MESSAGES_SQL, retention_days, normalized_now)
        return _rowcount(status)


class InMemoryVoiceMessageStore:
    """Хранилище голосовых сообщений в памяти — тесты и offline-запуски.

    Семантика повторяет PostgreSQL: id выдаётся один раз и сохраняется,
    due-выборка — только pending с next_attempt_at <= now в порядке
    (next_attempt_at, created_at, id), терминальные статусы не
    перезаписываются. `failure` имитирует сбой БД (DatabaseError) во всех
    операциях; `clock` задаёт «сейчас» для cleanup по умолчанию.
    """

    def __init__(
        self,
        *,
        failure: DatabaseError | None = None,
        clock: Callable[[], datetime] | None = None,
        notification_events: InMemoryNotificationEventStore | None = None,
    ) -> None:
        self._messages: dict[uuid.UUID, VoiceMessage] = {}
        self._failure = failure
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._notification_events = notification_events or InMemoryNotificationEventStore(
            clock=self._clock
        )

    @property
    def notification_events(self) -> InMemoryNotificationEventStore:
        return self._notification_events

    def _raise_failure(self) -> None:
        if self._failure is not None:
            raise self._failure

    async def enqueue(self, source: str, text: str, now: datetime) -> VoiceMessage:
        self._raise_failure()
        when = _normalize_dt(now)
        message = VoiceMessage(
            id=uuid.uuid4(),
            source=source,
            text=text,
            status="pending",
            attempts=0,
            next_attempt_at=when,
            last_error=None,
            created_at=when,
            sent_at=None,
        )
        self._messages[message.id] = message
        return message

    async def due_messages(self, now: datetime, limit: int = 50) -> list[VoiceMessage]:
        self._raise_failure()
        reference = _normalize_dt(now)
        due = [
            message
            for message in self._messages.values()
            if message.status == "pending" and message.next_attempt_at <= reference
        ]
        due.sort(key=lambda m: (m.next_attempt_at, m.created_at, str(m.id)))
        return due[:limit]

    async def mark_message_sent(self, message_id: uuid.UUID, now: datetime) -> bool:
        self._raise_failure()
        message = self._messages.get(message_id)
        if message is None or message.status != "pending":
            return False
        when = _normalize_dt(now)
        # Запись в ленту идёт до смены статуса: сбой ленты оставляет pending.
        self._notification_events.record_event(
            dedup_key=f"chat_voice:{message.id}",
            source="chat_voice",
            channel="voice",
            text=message.text,
            camera=None,
            zone=None,
            label=None,
            media_kind=None,
            occurred_at=message.created_at,
            delivered_at=when,
        )
        self._messages[message_id] = VoiceMessage(
            id=message.id,
            source=message.source,
            text=message.text,
            status="sent",
            attempts=message.attempts,
            next_attempt_at=message.next_attempt_at,
            last_error=None,
            created_at=message.created_at,
            sent_at=when,
        )
        return True

    async def mark_message_retry(
        self,
        message_id: uuid.UUID,
        attempts: int,
        next_attempt_at: datetime,
        error: str,
    ) -> bool:
        self._raise_failure()
        message = self._messages.get(message_id)
        if message is None or message.status != "pending":
            return False
        self._messages[message_id] = VoiceMessage(
            id=message.id,
            source=message.source,
            text=message.text,
            status="pending",
            attempts=attempts,
            next_attempt_at=_normalize_dt(next_attempt_at),
            last_error=error,
            created_at=message.created_at,
            sent_at=None,
        )
        return True

    async def mark_message_failed(self, message_id: uuid.UUID, error: str, attempts: int) -> bool:
        self._raise_failure()
        message = self._messages.get(message_id)
        if message is None or message.status != "pending":
            return False
        self._messages[message_id] = VoiceMessage(
            id=message.id,
            source=message.source,
            text=message.text,
            status="failed",
            attempts=attempts,
            next_attempt_at=message.next_attempt_at,
            last_error=error,
            created_at=message.created_at,
            sent_at=None,
        )
        return True

    async def mark_message_cancelled(self, message_id: uuid.UUID, error: str) -> bool:
        self._raise_failure()
        message = self._messages.get(message_id)
        if message is None or message.status != "pending":
            return False
        self._messages[message_id] = VoiceMessage(
            id=message.id,
            source=message.source,
            text=message.text,
            status="cancelled",
            attempts=message.attempts,
            next_attempt_at=message.next_attempt_at,
            last_error=error,
            created_at=message.created_at,
            sent_at=None,
        )
        return True

    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int:
        self._raise_failure()
        if retention_days < 1:
            raise ValueError("retention_days должен быть положительным")
        reference = _normalize_dt(now or self._clock())
        cutoff = reference - timedelta(days=retention_days)
        stale_ids = [
            message_id
            for message_id, message in self._messages.items()
            if message.status != "pending" and message.created_at < cutoff
        ]
        for message_id in stale_ids:
            del self._messages[message_id]
        return len(stale_ids)
