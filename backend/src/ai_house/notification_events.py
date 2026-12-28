"""Лента доставленных уведомлений (миграция 0012_notification_events).

Одна запись на логическое уведомление (сценарий/голос чата/Frigate),
дедупликация по `dedup_key` (`ON CONFLICT DO NOTHING`). Запись создаётся
атомарно с переходом доставки в `sent` в той же транзакции; для этого
используется общий помощник `insert_notification_event` поверх уже открытого
соединения. `NotificationEventStore` — список последних доставленных событий
(новые первыми, лимит в SQL) и очистка по retention; PostgreSQL в
продакшене (`PostgresNotificationEventStore`) и память в тестах
(`InMemoryNotificationEventStore`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

import asyncpg

from ai_house.db import Database, DatabaseError, db_operation

NotificationEventSource = Literal["scenario", "chat_voice", "frigate"]
NotificationEventChannel = Literal["telegram", "voice"]
NotificationMediaKind = Literal["photo", "video"]
MAX_NOTIFICATION_TEXT_LENGTH = 5000


@dataclass(frozen=True)
class NotificationEvent:
    """Запись ленты доставленных уведомлений."""

    id: int
    dedup_key: str
    source: NotificationEventSource
    channel: NotificationEventChannel
    text: str
    camera: str | None
    zone: str | None
    label: str | None
    media_kind: NotificationMediaKind | None
    occurred_at: datetime
    delivered_at: datetime


class NotificationEventStore(Protocol):
    """Хранилище ленты уведомлений (PostgreSQL в продакшене, память в тестах)."""

    async def list_recent(
        self, now: datetime, hours: int, limit: int
    ) -> list[NotificationEvent]: ...
    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int: ...


def _normalize_dt(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def truncate_notification_text(text: str, limit: int = MAX_NOTIFICATION_TEXT_LENGTH) -> str:
    """Обрезает текст уведомления до лимита CHECK (5000 символов)."""
    if len(text) <= limit:
        return text
    return text[:limit]


_EVENT_COLUMNS = (
    "id, dedup_key, source, channel, text, camera, zone, label, media_kind, "
    "occurred_at, delivered_at"
)
_INSERT_EVENT_SQL = """
INSERT INTO notification_events
    (dedup_key, source, channel, text, camera, zone, label, media_kind,
     occurred_at, delivered_at)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
ON CONFLICT (dedup_key) DO NOTHING
"""
_SELECT_RECENT_SQL = f"""
SELECT {_EVENT_COLUMNS} FROM notification_events
WHERE delivered_at >= $1::timestamptz - make_interval(hours => $2::int)
ORDER BY delivered_at DESC, id DESC
LIMIT $3
"""
_CLEANUP_EVENTS_SQL = (
    "DELETE FROM notification_events "
    "WHERE delivered_at < COALESCE($2::timestamptz, now() - make_interval(days => $1))"
)


async def insert_notification_event(
    connection: asyncpg.Connection,
    *,
    dedup_key: str,
    source: NotificationEventSource,
    channel: NotificationEventChannel,
    text: str,
    occurred_at: datetime,
    delivered_at: datetime,
    camera: str | None = None,
    zone: str | None = None,
    label: str | None = None,
    media_kind: NotificationMediaKind | None = None,
) -> None:
    """Вставляет событие в ленту через уже открытое соединение/транзакцию.

    Повторный `dedup_key` игнорируется (`ON CONFLICT DO NOTHING`) — несколько
    получателей одного логического уведомления дают одну запись.
    """
    await connection.execute(
        _INSERT_EVENT_SQL,
        dedup_key,
        source,
        channel,
        truncate_notification_text(text),
        camera,
        zone,
        label,
        media_kind,
        _normalize_dt(occurred_at),
        _normalize_dt(delivered_at),
    )


def _row_to_event(row: asyncpg.Record) -> NotificationEvent:
    return NotificationEvent(
        id=int(row["id"]),
        dedup_key=row["dedup_key"],
        source=row["source"],
        channel=row["channel"],
        text=row["text"],
        camera=row["camera"],
        zone=row["zone"],
        label=row["label"],
        media_kind=row["media_kind"],
        occurred_at=row["occurred_at"],
        delivered_at=row["delivered_at"],
    )


def _rowcount(status: str) -> int:
    try:
        return int(status.rsplit(" ", 1)[1])
    except (IndexError, ValueError):
        return 0


class PostgresNotificationEventStore:
    """Лента уведомлений в PostgreSQL (миграция 0012)."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def list_recent(self, now: datetime, hours: int, limit: int) -> list[NotificationEvent]:
        if hours < 1:
            raise ValueError("hours должен быть положительным")
        if limit < 1:
            raise ValueError("limit должен быть положительным")
        async with db_operation("чтение ленты уведомлений"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(_SELECT_RECENT_SQL, _normalize_dt(now), hours, limit)
        return [_row_to_event(row) for row in rows]

    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int:
        if retention_days < 1:
            raise ValueError("retention_days должен быть положительным")
        normalized_now = None if now is None else _normalize_dt(now)
        async with db_operation("очистка ленты уведомлений"):
            pool = await self._database.get_pool()
            status = await pool.execute(_CLEANUP_EVENTS_SQL, retention_days, normalized_now)
        return _rowcount(status)


class InMemoryNotificationEventStore:
    """Лента уведомлений в памяти — тесты и offline-запуски. Не для продакшена.

    Семантика повторяет PostgreSQL: id возрастает, `record_event` игнорирует
    повторный `dedup_key`, `list_recent` сортирует по (delivered_at, id) по
    убыванию и фильтрует по окну часов, `cleanup` удаляет записи старше
    retention_days по delivered_at. `failure` имитирует сбой БД.
    """

    def __init__(
        self,
        *,
        failure: DatabaseError | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._events: dict[str, NotificationEvent] = {}
        self._next_id = 1
        self._failure = failure
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    def _raise_failure(self) -> None:
        if self._failure is not None:
            raise self._failure

    def record_event(
        self,
        *,
        dedup_key: str,
        source: NotificationEventSource,
        channel: NotificationEventChannel,
        text: str,
        occurred_at: datetime,
        delivered_at: datetime,
        camera: str | None = None,
        zone: str | None = None,
        label: str | None = None,
        media_kind: NotificationMediaKind | None = None,
    ) -> bool:
        """Синхронная запись события (аналог INSERT ... ON CONFLICT DO NOTHING)."""
        self._raise_failure()
        if dedup_key in self._events:
            return False
        event = NotificationEvent(
            id=self._next_id,
            dedup_key=dedup_key,
            source=source,
            channel=channel,
            text=truncate_notification_text(text),
            camera=camera,
            zone=zone,
            label=label,
            media_kind=media_kind,
            occurred_at=_normalize_dt(occurred_at),
            delivered_at=_normalize_dt(delivered_at),
        )
        self._next_id += 1
        self._events[dedup_key] = event
        return True

    async def list_recent(self, now: datetime, hours: int, limit: int) -> list[NotificationEvent]:
        self._raise_failure()
        if hours < 1:
            raise ValueError("hours должен быть положительным")
        if limit < 1:
            raise ValueError("limit должен быть положительным")
        cutoff = _normalize_dt(now) - timedelta(hours=hours)
        selected = [event for event in self._events.values() if event.delivered_at >= cutoff]
        selected.sort(key=lambda event: (event.delivered_at, event.id), reverse=True)
        return selected[:limit]

    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int:
        self._raise_failure()
        if retention_days < 1:
            raise ValueError("retention_days должен быть положительным")
        reference = _normalize_dt(now or self._clock())
        cutoff = reference - timedelta(days=retention_days)
        stale_keys = [key for key, event in self._events.items() if event.delivered_at < cutoff]
        for key in stale_keys:
            del self._events[key]
        return len(stale_keys)
