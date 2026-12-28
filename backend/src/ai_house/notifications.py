"""Хранилище уведомлений о детекциях Frigate: receipts, эпизоды, медиа-доставки, курсор.

Схема — миграции 0002/0004/0005: frigate_event_receipts (решение по каждому
событию, дедупликация по event_id; блокируют только терминальные решения —
queued лишь для аудита, но может быть обновлён до терминального),
frigate_event_episodes (длинное событие разбито на эпизоды по
FRIGATE_NOTIFY_EVENT_MAX_SECONDS; episode_id = "<event_id>:<index>";
закрытие обязательно проставляет ended_at), frigate_media_deliveries
(доставка фото/видео эпизода одному chat_id со статусами
pending/sent/failed/cancelled, попытками и backoff),
frigate_notification_cursor (last_start_time — точка опроса /api/events).
Создание/закрытие эпизода вместе с его доставками — атомарные операции
(start_episode_with_photo / finish_episode_with_media); прекращение
отслеживания события — abandon_event_episodes (одна транзакция: открытые
эпизоды закрываются, pending-доставки всех эпизодов события отменяются).
PostgreSQL —
продакшен; InMemoryNotificationStore — тесты и offline-запуски.
Сбои БД — DatabaseError из db.py (без секретов).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

import asyncpg

from ai_house.db import Database, DatabaseError, db_operation
from ai_house.notification_events import (
    InMemoryNotificationEventStore,
    insert_notification_event,
)

logger = logging.getLogger(__name__)

Decision = Literal["queued", "watch_disabled", "stale", "unsupported", "false_positive"]
EpisodeStatus = Literal["open", "closed"]
EndReason = Literal["event_ended", "max_duration", "watch_disabled", "false_positive"]
MediaKind = Literal["photo", "video"]
DeliveryStatus = Literal["pending", "sent", "failed", "cancelled"]

_QUEUED_DECISION: Decision = "queued"


@dataclass(frozen=True)
class Episode:
    """Эпизод события: отрезок не длиннее FRIGATE_NOTIFY_EVENT_MAX_SECONDS."""

    episode_id: str  # "<event_id>:<episode_index>"
    event_id: str
    episode_index: int
    camera: str
    label: str
    started_at: float  # epoch seconds UTC
    ended_at: float | None
    status: EpisodeStatus
    end_reason: EndReason | None
    created_at: datetime


@dataclass(frozen=True)
class MediaDelivery:
    """Доставка фото/видео эпизода одному получателю + данные эпизода для подписи."""

    episode_id: str
    event_id: str
    kind: MediaKind
    chat_id: int
    status: DeliveryStatus
    attempts: int
    next_attempt_at: datetime
    last_error: str | None
    created_at: datetime
    sent_at: datetime | None
    camera: str
    label: str
    started_at: float
    ended_at: float | None
    episode_index: int


class NotificationStore(Protocol):
    """Хранилище уведомлений (PostgreSQL в продакшене, память в тестах)."""

    # Курсор опроса /api/events
    async def get_cursor(self) -> float | None: ...
    async def init_cursor(self, now_epoch: float) -> None: ...
    async def advance_cursor(self, last_start_time: float) -> None: ...
    # Receipts: решение по событию (queued не блокирует обработку)
    async def has_receipt(self, event_id: str) -> bool: ...
    async def has_terminal_receipt(self, event_id: str) -> Decision | None: ...
    async def record_receipt(
        self, event_id: str, camera: str, label: str, start_time: float, decision: Decision
    ) -> None: ...
    # Эпизоды
    async def get_episodes(self, event_id: str) -> list[Episode]: ...
    async def get_open_episode(self, event_id: str) -> Episode | None: ...
    async def list_open_episodes(self) -> list[Episode]: ...
    async def create_episode(
        self, event_id: str, index: int, camera: str, label: str, started_at: float
    ) -> Episode: ...
    async def close_episode(self, episode_id: str, ended_at: float, reason: EndReason) -> bool: ...
    async def close_all_open_episodes(self, reason: EndReason, ended_at: float) -> int: ...
    # Атомарное прекращение отслеживания события: открытые эпизоды закрываются,
    # pending-доставки всех эпизодов события отменяются.
    async def abandon_event_episodes(
        self, event_id: str, ended_at: float, reason: EndReason
    ) -> int: ...
    # Атомарные операции рабочего цикла: эпизод + его доставки в одной транзакции
    async def start_episode_with_photo(
        self,
        event_id: str,
        index: int,
        camera: str,
        label: str,
        started_at: float,
        chat_ids: Sequence[int],
        photo_next_attempt_at: datetime | None = None,
    ) -> Episode: ...
    async def finish_episode_with_media(
        self,
        episode_id: str,
        ended_at: float,
        reason: EndReason,
        *,
        video: bool,
        video_next_attempt_at: datetime | None = None,
        chat_ids: Sequence[int] = (),
    ) -> bool: ...
    # Медиа-доставки
    async def enqueue_media(
        self,
        episode_id: str,
        kind: MediaKind,
        chat_ids: Sequence[int],
        next_attempt_at: datetime | None = None,
    ) -> None: ...
    async def due_deliveries(self, now: datetime, limit: int = 50) -> list[MediaDelivery]: ...
    async def mark_sent(
        self,
        episode_id: str,
        kind: MediaKind,
        chat_id: int,
        now: datetime,
        caption: str | None = None,
    ) -> bool: ...
    async def mark_failed(
        self, episode_id: str, kind: MediaKind, chat_id: int, error: str, attempts: int
    ) -> bool: ...
    async def mark_retry(
        self,
        episode_id: str,
        kind: MediaKind,
        chat_id: int,
        attempts: int,
        next_attempt_at: datetime,
        error: str,
    ) -> bool: ...
    async def cancel_pending_deliveries(self) -> int: ...
    async def cancel_episode_deliveries(self, episode_id: str) -> int: ...
    # Очистка старых receipts/эпизодов (доставки — каскадно)
    async def cleanup(self, retention_days: int) -> int: ...


_SELECT_CURSOR_SQL = "SELECT last_start_time FROM frigate_notification_cursor WHERE id"
_INIT_CURSOR_SQL = """
INSERT INTO frigate_notification_cursor (id, last_start_time)
VALUES (true, $1)
ON CONFLICT (id) DO NOTHING
"""
# Курсор двигается только вперёд: откат (например, гонка с другим воркером) игнорируется.
_ADVANCE_CURSOR_SQL = """
INSERT INTO frigate_notification_cursor (id, last_start_time, updated_at)
VALUES (true, $1, now())
ON CONFLICT (id) DO UPDATE
    SET last_start_time = EXCLUDED.last_start_time, updated_at = now()
    WHERE frigate_notification_cursor.last_start_time < EXCLUDED.last_start_time
"""
_HAS_RECEIPT_SQL = "SELECT 1 FROM frigate_event_receipts WHERE event_id = $1"
# Блокирует обработку только терминальное решение; queued — отметка для аудита.
_HAS_TERMINAL_RECEIPT_SQL = (
    "SELECT decision FROM frigate_event_receipts WHERE event_id = $1 AND decision <> 'queued'"
)
# Receipt перезаписывается только queued → терминальное (например, событие
# стало false_positive после аудита); терминальное решение неизменяемо.
_INSERT_RECEIPT_SQL = """
INSERT INTO frigate_event_receipts (event_id, camera, label, start_time, decision)
VALUES ($1, $2, $3, $4, $5)
ON CONFLICT (event_id) DO UPDATE
    SET decision = EXCLUDED.decision, camera = EXCLUDED.camera, label = EXCLUDED.label,
        start_time = EXCLUDED.start_time, processed_at = now()
    WHERE frigate_event_receipts.decision = 'queued'
"""
_SELECT_EPISODES_SQL = """
SELECT episode_id, event_id, episode_index, camera, label, started_at, ended_at,
       status, end_reason, created_at
FROM frigate_event_episodes
WHERE event_id = $1
ORDER BY episode_index
"""
_SELECT_OPEN_EPISODE_SQL = """
SELECT episode_id, event_id, episode_index, camera, label, started_at, ended_at,
       status, end_reason, created_at
FROM frigate_event_episodes
WHERE event_id = $1 AND status = 'open'
ORDER BY episode_index
LIMIT 1
"""
_SELECT_OPEN_EPISODES_SQL = """
SELECT episode_id, event_id, episode_index, camera, label, started_at, ended_at,
       status, end_reason, created_at
FROM frigate_event_episodes
WHERE status = 'open'
ORDER BY event_id, episode_index
"""
# ON CONFLICT по (event_id, episode_index): повторный цикл не создаёт дублей,
# RETURNING пуст при конфликте — тогда берём существующую строку.
_INSERT_EPISODE_SQL = """
INSERT INTO frigate_event_episodes
    (episode_id, event_id, episode_index, camera, label, started_at, status)
VALUES ($1, $2, $3, $4, $5, $6, 'open')
ON CONFLICT (event_id, episode_index) DO NOTHING
RETURNING episode_id, event_id, episode_index, camera, label, started_at, ended_at,
          status, end_reason, created_at
"""
_SELECT_EPISODE_BY_INDEX_SQL = """
SELECT episode_id, event_id, episode_index, camera, label, started_at, ended_at,
       status, end_reason, created_at
FROM frigate_event_episodes
WHERE event_id = $1 AND episode_index = $2
"""
# Закрытие только открытого эпизода: уже закрытый не перезаписывается.
_CLOSE_EPISODE_SQL = """
UPDATE frigate_event_episodes
SET status = 'closed', ended_at = $2, end_reason = $3
WHERE episode_id = $1 AND status = 'open'
"""
_CLOSE_ALL_OPEN_EPISODES_SQL = """
UPDATE frigate_event_episodes
SET status = 'closed', ended_at = $2, end_reason = $1
WHERE status = 'open'
"""
_INSERT_MEDIA_SQL = """
INSERT INTO frigate_media_deliveries (episode_id, kind, chat_id, next_attempt_at)
VALUES ($1, $2, $3, COALESCE($4, now()))
ON CONFLICT (episode_id, kind, chat_id) DO NOTHING
"""
# Фото всегда раньше видео (в том числе раньше старых видео-ретраев):
# приоритет свежих уведомлений над повторами — ORDER BY начинается с kind.
_SELECT_DUE_SQL = """
SELECT d.episode_id, d.kind, d.chat_id, d.status, d.attempts, d.next_attempt_at, d.last_error,
       d.created_at, d.sent_at,
       e.event_id, e.episode_index, e.camera, e.label, e.started_at, e.ended_at
FROM frigate_media_deliveries d
JOIN frigate_event_episodes e ON e.episode_id = d.episode_id
WHERE d.status = 'pending' AND d.next_attempt_at <= $1
ORDER BY CASE d.kind WHEN 'photo' THEN 0 ELSE 1 END, d.next_attempt_at, d.created_at,
         d.episode_id, d.chat_id
LIMIT $2
"""
_MARK_SENT_SQL = """
UPDATE frigate_media_deliveries
SET status = 'sent', sent_at = $4, last_error = NULL
WHERE episode_id = $1 AND kind = $2 AND chat_id = $3 AND status = 'pending'
"""
_SELECT_EPISODE_EVENT_DATA_SQL = """
SELECT camera, label, to_timestamp(started_at) AS started_at
FROM frigate_event_episodes
WHERE episode_id = $1
"""
_MARK_FAILED_SQL = """
UPDATE frigate_media_deliveries
SET status = 'failed', last_error = $4, attempts = $5
WHERE episode_id = $1 AND kind = $2 AND chat_id = $3 AND status = 'pending'
"""
_MARK_RETRY_SQL = """
UPDATE frigate_media_deliveries
SET attempts = $4, next_attempt_at = $5, last_error = $6
WHERE episode_id = $1 AND kind = $2 AND chat_id = $3 AND status = 'pending'
"""
_CANCEL_PENDING_SQL = (
    "UPDATE frigate_media_deliveries SET status = 'cancelled' WHERE status = 'pending'"
)
_CANCEL_EPISODE_PENDING_SQL = """
UPDATE frigate_media_deliveries
SET status = 'cancelled'
WHERE episode_id = $1 AND status = 'pending'
"""
# Прекращение отслеживания события (терминальное решение / 404 при доборе):
# закрыть все открытые эпизоды события и отменить pending-доставки ВСЕХ его
# эпизодов — включая уже закрытые (хвостовое видео события больше неактуально).
_ABANDON_CLOSE_EPISODES_SQL = """
UPDATE frigate_event_episodes
SET status = 'closed', ended_at = $2, end_reason = $3
WHERE event_id = $1 AND status = 'open'
"""
_ABANDON_CANCEL_DELIVERIES_SQL = """
UPDATE frigate_media_deliveries
SET status = 'cancelled'
WHERE status = 'pending'
  AND episode_id IN (SELECT episode_id FROM frigate_event_episodes WHERE event_id = $1)
"""
# Очистка: receipts по processed_at, эпизоды по created_at (доставки — каскадно).
_CLEANUP_RECEIPTS_SQL = (
    "DELETE FROM frigate_event_receipts WHERE processed_at < now() - make_interval(days => $1)"
)
_CLEANUP_EPISODES_SQL = (
    "DELETE FROM frigate_event_episodes WHERE created_at < now() - make_interval(days => $1)"
)


class PostgresNotificationStore:
    """Хранилище уведомлений в PostgreSQL (миграции 0002/0004/0005, параметризованный SQL).

    `create_episode` идемпотентен (ON CONFLICT по event_id+index, существующая
    строка возвращается как есть), `close_episode` меняет только открытый
    эпизод, `abandon_event_episodes` атомарно закрывает открытые эпизоды
    события и отменяет pending-доставки всех его эпизодов, `enqueue_media`
    не дублирует доставки (ON CONFLICT по episode_id+kind+chat_id).
    `mark_sent`/`mark_failed`/`mark_retry` действуют
    только на pending-доставки: терминальные статусы не перезаписываются;
    `mark_failed` фиксирует фактическое число попыток. Курсор двигается только
    вперёд: рестарт между записью состояния и сдвигом курсора безопасен —
    окно перекрытия опроса и дедупликация исключают повторные уведомления.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    async def get_cursor(self) -> float | None:
        async with db_operation("чтение курсора уведомлений"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(_SELECT_CURSOR_SQL)
        return None if row is None else float(row["last_start_time"])

    async def init_cursor(self, now_epoch: float) -> None:
        async with db_operation("инициализация курсора уведомлений"):
            pool = await self._database.get_pool()
            await pool.execute(_INIT_CURSOR_SQL, now_epoch)

    async def advance_cursor(self, last_start_time: float) -> None:
        async with db_operation("сдвиг курсора уведомлений"):
            pool = await self._database.get_pool()
            await pool.execute(_ADVANCE_CURSOR_SQL, last_start_time)

    async def has_receipt(self, event_id: str) -> bool:
        async with db_operation("проверка receipt уведомления"):
            pool = await self._database.get_pool()
            return await pool.fetchval(_HAS_RECEIPT_SQL, event_id) is not None

    async def has_terminal_receipt(self, event_id: str) -> Decision | None:
        async with db_operation("проверка терминального receipt"):
            pool = await self._database.get_pool()
            decision = await pool.fetchval(_HAS_TERMINAL_RECEIPT_SQL, event_id)
        if decision is None:
            return None
        return decision  # type: ignore[no-any-return]  # CHECK в БД ограничивает значения

    async def record_receipt(
        self, event_id: str, camera: str, label: str, start_time: float, decision: Decision
    ) -> None:
        async with db_operation("запись receipt уведомления"):
            pool = await self._database.get_pool()
            await pool.execute(_INSERT_RECEIPT_SQL, event_id, camera, label, start_time, decision)

    async def get_episodes(self, event_id: str) -> list[Episode]:
        async with db_operation("чтение эпизодов события"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(_SELECT_EPISODES_SQL, event_id)
        return [_row_to_episode(row) for row in rows]

    async def get_open_episode(self, event_id: str) -> Episode | None:
        async with db_operation("чтение открытого эпизода события"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(_SELECT_OPEN_EPISODE_SQL, event_id)
        return None if row is None else _row_to_episode(row)

    async def list_open_episodes(self) -> list[Episode]:
        """Все открытые эпизоды (в результатах — event_id для добора событий)."""
        async with db_operation("чтение открытых эпизодов"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(_SELECT_OPEN_EPISODES_SQL)
        return [_row_to_episode(row) for row in rows]

    async def create_episode(
        self, event_id: str, index: int, camera: str, label: str, started_at: float
    ) -> Episode:
        async with db_operation("создание эпизода события"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(
                _INSERT_EPISODE_SQL,
                f"{event_id}:{index}",
                event_id,
                index,
                camera,
                label,
                started_at,
            )
            if row is None:
                # Эпизод уже создан (повторный цикл/рестарт) — берём существующий.
                row = await pool.fetchrow(_SELECT_EPISODE_BY_INDEX_SQL, event_id, index)
        if row is None:  # pragma: no cover - ON CONFLICT гарантирует существование строки
            raise DatabaseError(f"эпизод {event_id}:{index} не найден после вставки")
        return _row_to_episode(row)

    async def close_episode(self, episode_id: str, ended_at: float, reason: EndReason) -> bool:
        async with db_operation("закрытие эпизода"):
            pool = await self._database.get_pool()
            status = await pool.execute(_CLOSE_EPISODE_SQL, episode_id, ended_at, reason)
        return _rowcount(status) > 0

    async def close_all_open_episodes(self, reason: EndReason, ended_at: float) -> int:
        """Закрывает все открытые эпизоды с причиной reason и временем ended_at.

        ended_at обязателен: эпизод без времени конца ломает цепочку следующих
        эпизодов (старт «от конца предыдущего») и связи delivery-записей.
        """
        async with db_operation("закрытие открытых эпизодов"):
            pool = await self._database.get_pool()
            status = await pool.execute(_CLOSE_ALL_OPEN_EPISODES_SQL, reason, ended_at)
        return _rowcount(status)

    async def abandon_event_episodes(
        self, event_id: str, ended_at: float, reason: EndReason
    ) -> int:
        """Атомарно (одна транзакция) прекращает эпизоды события.

        Закрывает все открытые эпизоды события (ended_at, reason) и отменяет
        pending-доставки ВСЕХ эпизодов события — включая уже закрытые:
        хвостовое видео события, покидающего отслеживание, больше неактуально.
        Отправленное не откатывается. Возвращает число закрытых эпизодов.
        Идемпотентно: повторный вызов закрывает 0 эпизодов и не находит
        pending-доставок (дочищает остатки после сбоя).
        """
        async with db_operation("прекращение эпизодов события"):
            pool = await self._database.get_pool()
            async with pool.acquire() as connection:
                async with connection.transaction():
                    status = await connection.execute(
                        _ABANDON_CLOSE_EPISODES_SQL, event_id, ended_at, reason
                    )
                    closed = _rowcount(status)
                    await connection.execute(_ABANDON_CANCEL_DELIVERIES_SQL, event_id)
        return closed

    async def start_episode_with_photo(
        self,
        event_id: str,
        index: int,
        camera: str,
        label: str,
        started_at: float,
        chat_ids: Sequence[int],
        photo_next_attempt_at: datetime | None = None,
    ) -> Episode:
        """Атомарно: эпизод (идемпотентно) + фото-доставки для chat_ids.

        Эпизод вставляется с ON CONFLICT DO NOTHING (повторный цикл/рестарт
        возвращает существующий); фото-доставки добавляются только если эпизод
        открыт — для уже закрытого эпизода доставки не создаются. Всё в одной
        транзакции: сбой не оставляет эпизод без доставок и наоборот.
        """
        async with db_operation("создание эпизода с фото-доставками"):
            pool = await self._database.get_pool()
            async with pool.acquire() as connection:
                async with connection.transaction():
                    row = await connection.fetchrow(
                        _INSERT_EPISODE_SQL,
                        f"{event_id}:{index}",
                        event_id,
                        index,
                        camera,
                        label,
                        started_at,
                    )
                    if row is None:
                        row = await connection.fetchrow(
                            _SELECT_EPISODE_BY_INDEX_SQL, event_id, index
                        )
                    if row is None:  # pragma: no cover - конфликт гарантирует строку
                        raise DatabaseError(f"эпизод {event_id}:{index} не найден после вставки")
                    episode = _row_to_episode(row)
                    if episode.status == "open":
                        for chat_id in chat_ids:
                            await connection.execute(
                                _INSERT_MEDIA_SQL,
                                episode.episode_id,
                                "photo",
                                chat_id,
                                photo_next_attempt_at,
                            )
        return episode

    async def finish_episode_with_media(
        self,
        episode_id: str,
        ended_at: float,
        reason: EndReason,
        *,
        video: bool,
        video_next_attempt_at: datetime | None = None,
        chat_ids: Sequence[int] = (),
    ) -> bool:
        """Атомарно: закрытие открытого эпизода + видео-доставки (если video).

        UPDATE действует только на открытый эпизод; доставки добавляются лишь
        когда эпизод был закрыт этим вызовом — повторный вызов возвращает False
        и не дублирует видео. Всё в одной транзакции.
        """
        async with db_operation("закрытие эпизода с медиа-доставками"):
            pool = await self._database.get_pool()
            async with pool.acquire() as connection:
                async with connection.transaction():
                    status = await connection.execute(
                        _CLOSE_EPISODE_SQL, episode_id, ended_at, reason
                    )
                    closed = _rowcount(status) > 0
                    if closed and video:
                        for chat_id in chat_ids:
                            await connection.execute(
                                _INSERT_MEDIA_SQL,
                                episode_id,
                                "video",
                                chat_id,
                                video_next_attempt_at,
                            )
        return closed

    async def enqueue_media(
        self,
        episode_id: str,
        kind: MediaKind,
        chat_ids: Sequence[int],
        next_attempt_at: datetime | None = None,
    ) -> None:
        if not chat_ids:
            return
        async with db_operation("планирование медиа-доставок"):
            pool = await self._database.get_pool()
            async with pool.acquire() as connection:
                async with connection.transaction():
                    for chat_id in chat_ids:
                        await connection.execute(
                            _INSERT_MEDIA_SQL, episode_id, kind, chat_id, next_attempt_at
                        )

    async def due_deliveries(self, now: datetime, limit: int = 50) -> list[MediaDelivery]:
        async with db_operation("выборка медиа-доставок"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(_SELECT_DUE_SQL, now, limit)
        return [_row_to_delivery(row) for row in rows]

    async def mark_sent(
        self,
        episode_id: str,
        kind: MediaKind,
        chat_id: int,
        now: datetime,
        caption: str | None = None,
    ) -> bool:
        async with db_operation("отметка доставки sent"):
            pool = await self._database.get_pool()
            async with pool.acquire() as connection:
                async with connection.transaction():
                    status = await connection.execute(
                        _MARK_SENT_SQL, episode_id, kind, chat_id, now
                    )
                    if _rowcount(status) == 0:
                        return False
                    episode = await connection.fetchrow(_SELECT_EPISODE_EVENT_DATA_SQL, episode_id)
                    if episode is None:  # pragma: no cover - FK гарантирует строку
                        raise DatabaseError(f"эпизод {episode_id} не найден для события доставки")
                    text = caption if caption else f"{episode['label']} — {episode['camera']}"
                    await insert_notification_event(
                        connection,
                        dedup_key=f"frigate:{episode_id}:{kind}:telegram",
                        source="frigate",
                        channel="telegram",
                        text=text,
                        camera=episode["camera"],
                        zone=None,
                        label=episode["label"],
                        media_kind=kind,
                        occurred_at=episode["started_at"],
                        delivered_at=now,
                    )
        return True

    async def mark_failed(
        self, episode_id: str, kind: MediaKind, chat_id: int, error: str, attempts: int
    ) -> bool:
        async with db_operation("отметка доставки failed"):
            pool = await self._database.get_pool()
            status = await pool.execute(
                _MARK_FAILED_SQL, episode_id, kind, chat_id, error, attempts
            )
        return _rowcount(status) > 0

    async def mark_retry(
        self,
        episode_id: str,
        kind: MediaKind,
        chat_id: int,
        attempts: int,
        next_attempt_at: datetime,
        error: str,
    ) -> bool:
        async with db_operation("перенос доставки (retry)"):
            pool = await self._database.get_pool()
            status = await pool.execute(
                _MARK_RETRY_SQL, episode_id, kind, chat_id, attempts, next_attempt_at, error
            )
        return _rowcount(status) > 0

    async def cancel_pending_deliveries(self) -> int:
        async with db_operation("отмена pending-доставок"):
            pool = await self._database.get_pool()
            status = await pool.execute(_CANCEL_PENDING_SQL)
        return _rowcount(status)

    async def cancel_episode_deliveries(self, episode_id: str) -> int:
        """Отмена pending-доставок одного эпизода (событие покидает отслеживание)."""
        async with db_operation("отмена pending-доставок эпизода"):
            pool = await self._database.get_pool()
            status = await pool.execute(_CANCEL_EPISODE_PENDING_SQL, episode_id)
        return _rowcount(status)

    async def cleanup(self, retention_days: int) -> int:
        async with db_operation("очистка старых записей уведомлений"):
            pool = await self._database.get_pool()
            receipts = await pool.execute(_CLEANUP_RECEIPTS_SQL, retention_days)
            episodes = await pool.execute(_CLEANUP_EPISODES_SQL, retention_days)
        return _rowcount(receipts) + _rowcount(episodes)


def _rowcount(status: str) -> int:
    """Строка статуса asyncpg ('UPDATE 3' / 'DELETE 2') → число затронутых строк."""
    try:
        return int(status.rsplit(" ", 1)[1])
    except (IndexError, ValueError):
        return 0


_EPISODE_COLUMNS = (
    "episode_id",
    "event_id",
    "episode_index",
    "camera",
    "label",
    "started_at",
    "ended_at",
    "status",
    "end_reason",
    "created_at",
)


def _row_to_episode(row: asyncpg.Record) -> Episode:
    return Episode(
        episode_id=row["episode_id"],
        event_id=row["event_id"],
        episode_index=row["episode_index"],
        camera=row["camera"],
        label=row["label"],
        started_at=float(row["started_at"]),
        ended_at=None if row["ended_at"] is None else float(row["ended_at"]),
        status=row["status"],
        end_reason=row["end_reason"],
        created_at=row["created_at"],
    )


def _row_to_delivery(row: asyncpg.Record) -> MediaDelivery:
    return MediaDelivery(
        episode_id=row["episode_id"],
        event_id=row["event_id"],
        kind=row["kind"],
        chat_id=row["chat_id"],
        status=row["status"],
        attempts=row["attempts"],
        next_attempt_at=row["next_attempt_at"],
        last_error=row["last_error"],
        created_at=row["created_at"],
        sent_at=row["sent_at"],
        camera=row["camera"],
        label=row["label"],
        started_at=float(row["started_at"]),
        ended_at=None if row["ended_at"] is None else float(row["ended_at"]),
        episode_index=row["episode_index"],
    )


@dataclass(frozen=True)
class _ReceiptRow:
    """Внутренняя запись receipt в памяти (аналог строки frigate_event_receipts)."""

    camera: str
    label: str
    start_time: float
    decision: Decision
    processed_at: datetime


class InMemoryNotificationStore:
    """Хранилище уведомлений в памяти — для тестов и offline-запусков. Не для продакшена.

    Семантика повторяет PostgreSQL: receipts перезаписываются только
    queued → терминальное (терминальное неизменяемо), эпизоды уникальны по
    (event_id, episode_index) (повторное создание возвращает существующий),
    close_episode меняет только открытый эпизод, close_all_open_episodes
    обязательно проставляет ended_at, abandon_event_episodes атомарно
    закрывает открытые эпизоды события и отменяет pending-доставки всех
    его эпизодов, start_episode_with_photo /
    finish_episode_with_media атомарны (эпизод + его доставки), доставки
    уникальны по (episode_id, kind, chat_id) и выбираются с фото всегда
    раньше видео; `mark_sent`/`mark_failed`/`mark_retry` меняют только
    pending-доставки. `failure` имитирует сбой БД (DatabaseError) во всех
    операциях; `clock` задаёт «сейчас» для дат.
    """

    def __init__(
        self,
        *,
        failure: DatabaseError | None = None,
        clock: Callable[[], datetime] | None = None,
        notification_events: InMemoryNotificationEventStore | None = None,
    ) -> None:
        self._cursor: float | None = None
        self._receipts: dict[str, _ReceiptRow] = {}
        self._episodes: dict[str, Episode] = {}
        self._deliveries: dict[tuple[str, MediaKind, int], MediaDelivery] = {}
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

    # --- Курсор ---

    async def get_cursor(self) -> float | None:
        self._raise_failure()
        return self._cursor

    async def init_cursor(self, now_epoch: float) -> None:
        self._raise_failure()
        if self._cursor is None:
            self._cursor = now_epoch

    async def advance_cursor(self, last_start_time: float) -> None:
        self._raise_failure()
        if self._cursor is None or last_start_time > self._cursor:
            self._cursor = last_start_time

    # --- Receipts ---

    async def has_receipt(self, event_id: str) -> bool:
        self._raise_failure()
        return event_id in self._receipts

    async def has_terminal_receipt(self, event_id: str) -> Decision | None:
        self._raise_failure()
        receipt = self._receipts.get(event_id)
        if receipt is None or receipt.decision == _QUEUED_DECISION:
            return None
        return receipt.decision

    async def record_receipt(
        self, event_id: str, camera: str, label: str, start_time: float, decision: Decision
    ) -> None:
        self._raise_failure()
        existing = self._receipts.get(event_id)
        if existing is not None:
            # Как в PostgreSQL: перезапись только queued → терминальное
            # (например, событие стало false_positive после аудита);
            # терминальное решение неизменяемо.
            if existing.decision == _QUEUED_DECISION:
                self._receipts[event_id] = _ReceiptRow(
                    camera=camera,
                    label=label,
                    start_time=start_time,
                    decision=decision,
                    processed_at=self._clock(),
                )
            return
        self._receipts[event_id] = _ReceiptRow(
            camera=camera,
            label=label,
            start_time=start_time,
            decision=decision,
            processed_at=self._clock(),
        )

    # --- Эпизоды ---

    async def get_episodes(self, event_id: str) -> list[Episode]:
        self._raise_failure()
        episodes = [episode for episode in self._episodes.values() if episode.event_id == event_id]
        return sorted(episodes, key=lambda episode: episode.episode_index)

    async def get_open_episode(self, event_id: str) -> Episode | None:
        self._raise_failure()
        for episode in self._episodes.values():
            if episode.event_id == event_id and episode.status == "open":
                return episode
        return None

    async def list_open_episodes(self) -> list[Episode]:
        self._raise_failure()
        open_episodes = [episode for episode in self._episodes.values() if episode.status == "open"]
        return sorted(open_episodes, key=lambda episode: (episode.event_id, episode.episode_index))

    async def create_episode(
        self, event_id: str, index: int, camera: str, label: str, started_at: float
    ) -> Episode:
        self._raise_failure()
        episode_id = f"{event_id}:{index}"
        existing = self._episodes.get(episode_id)
        if existing is not None:
            return existing
        episode = Episode(
            episode_id=episode_id,
            event_id=event_id,
            episode_index=index,
            camera=camera,
            label=label,
            started_at=started_at,
            ended_at=None,
            status="open",
            end_reason=None,
            created_at=self._clock(),
        )
        self._episodes[episode_id] = episode
        return episode

    async def close_episode(self, episode_id: str, ended_at: float, reason: EndReason) -> bool:
        self._raise_failure()
        episode = self._episodes.get(episode_id)
        if episode is None or episode.status != "open":
            return False
        self._episodes[episode_id] = replace(
            episode, status="closed", ended_at=ended_at, end_reason=reason
        )
        return True

    async def close_all_open_episodes(self, reason: EndReason, ended_at: float) -> int:
        """Как в PostgreSQL: ended_at обязателен (цепочка следующих эпизодов)."""
        self._raise_failure()
        closed = 0
        for episode_id, episode in self._episodes.items():
            if episode.status == "open":
                self._episodes[episode_id] = replace(
                    episode, status="closed", ended_at=ended_at, end_reason=reason
                )
                closed += 1
        return closed

    async def abandon_event_episodes(
        self, event_id: str, ended_at: float, reason: EndReason
    ) -> int:
        """Как в PostgreSQL: закрыть открытые эпизоды события + отменить pending
        доставки всех его эпизодов; атомарно (мутации без await внутри).

        Возвращает число закрытых эпизодов; идемпотентно.
        """
        self._raise_failure()
        closed = 0
        for episode_id, episode in self._episodes.items():
            if episode.event_id == event_id and episode.status == "open":
                self._episodes[episode_id] = replace(
                    episode, status="closed", ended_at=ended_at, end_reason=reason
                )
                closed += 1
        for key, delivery in self._deliveries.items():
            if delivery.event_id == event_id and delivery.status == "pending":
                self._deliveries[key] = replace(delivery, status="cancelled")
        return closed

    async def start_episode_with_photo(
        self,
        event_id: str,
        index: int,
        camera: str,
        label: str,
        started_at: float,
        chat_ids: Sequence[int],
        photo_next_attempt_at: datetime | None = None,
    ) -> Episode:
        """Атомарно (мутации без await внутри): эпизод + фото-доставки."""
        self._raise_failure()
        episode = await self.create_episode(event_id, index, camera, label, started_at)
        if episode.status == "open":
            self._enqueue_locked(episode, "photo", chat_ids, photo_next_attempt_at)
        return episode

    async def finish_episode_with_media(
        self,
        episode_id: str,
        ended_at: float,
        reason: EndReason,
        *,
        video: bool,
        video_next_attempt_at: datetime | None = None,
        chat_ids: Sequence[int] = (),
    ) -> bool:
        """Атомарно: закрытие открытого эпизода + видео-доставки (если video)."""
        self._raise_failure()
        episode = self._episodes.get(episode_id)
        if episode is None or episode.status != "open":
            return False
        closed = replace(episode, status="closed", ended_at=ended_at, end_reason=reason)
        self._episodes[episode_id] = closed
        if video:
            self._enqueue_locked(closed, "video", chat_ids, video_next_attempt_at)
        return True

    def _enqueue_locked(
        self,
        episode: Episode,
        kind: MediaKind,
        chat_ids: Sequence[int],
        next_attempt_at: datetime | None,
    ) -> None:
        """Вставка доставок без проверок/await — только из атомарных операций."""
        now = self._clock()
        attempt_at = next_attempt_at if next_attempt_at is not None else now
        for chat_id in chat_ids:
            key = (episode.episode_id, kind, chat_id)
            if key in self._deliveries:
                continue
            self._deliveries[key] = MediaDelivery(
                episode_id=episode.episode_id,
                event_id=episode.event_id,
                kind=kind,
                chat_id=chat_id,
                status="pending",
                attempts=0,
                next_attempt_at=attempt_at,
                last_error=None,
                created_at=now,
                sent_at=None,
                camera=episode.camera,
                label=episode.label,
                started_at=episode.started_at,
                ended_at=episode.ended_at,
                episode_index=episode.episode_index,
            )

    # --- Медиа-доставки ---

    async def enqueue_media(
        self,
        episode_id: str,
        kind: MediaKind,
        chat_ids: Sequence[int],
        next_attempt_at: datetime | None = None,
    ) -> None:
        self._raise_failure()
        if not chat_ids:
            return
        episode = self._episodes.get(episode_id)
        if episode is None:
            raise DatabaseError(f"эпизод {episode_id} не найден")
        now = self._clock()
        attempt_at = next_attempt_at if next_attempt_at is not None else now
        for chat_id in chat_ids:
            key = (episode_id, kind, chat_id)
            if key in self._deliveries:
                continue
            self._deliveries[key] = MediaDelivery(
                episode_id=episode_id,
                event_id=episode.event_id,
                kind=kind,
                chat_id=chat_id,
                status="pending",
                attempts=0,
                next_attempt_at=attempt_at,
                last_error=None,
                created_at=now,
                sent_at=None,
                camera=episode.camera,
                label=episode.label,
                started_at=episode.started_at,
                ended_at=episode.ended_at,
                episode_index=episode.episode_index,
            )

    async def due_deliveries(self, now: datetime, limit: int = 50) -> list[MediaDelivery]:
        self._raise_failure()
        due = [
            delivery
            for delivery in self._deliveries.values()
            if delivery.status == "pending" and delivery.next_attempt_at <= now
        ]
        # Как ORDER BY в PostgreSQL: фото всегда раньше видео (даже старых
        # видео-ретраев) — свежие уведомления не вытесняются повторами.
        due.sort(
            key=lambda delivery: (
                0 if delivery.kind == "photo" else 1,
                delivery.next_attempt_at,
                delivery.created_at,
                delivery.episode_id,
                delivery.chat_id,
            )
        )
        return due[:limit]

    async def mark_sent(
        self,
        episode_id: str,
        kind: MediaKind,
        chat_id: int,
        now: datetime,
        caption: str | None = None,
    ) -> bool:
        self._raise_failure()
        key = (episode_id, kind, chat_id)
        delivery = self._deliveries.get(key)
        if delivery is None or delivery.status != "pending":
            return False
        episode = self._episodes.get(episode_id)
        if episode is None:
            raise DatabaseError(f"эпизод {episode_id} не найден для события доставки")
        text = caption if caption else f"{episode.label} — {episode.camera}"
        # Запись в ленту идёт до смены статуса: сбой ленты оставляет pending.
        self._notification_events.record_event(
            dedup_key=f"frigate:{episode_id}:{kind}:telegram",
            source="frigate",
            channel="telegram",
            text=text,
            camera=episode.camera,
            zone=None,
            label=episode.label,
            media_kind=kind,
            occurred_at=datetime.fromtimestamp(episode.started_at, tz=UTC),
            delivered_at=now,
        )
        self._deliveries[key] = replace(delivery, status="sent", sent_at=now, last_error=None)
        return True

    async def mark_failed(
        self, episode_id: str, kind: MediaKind, chat_id: int, error: str, attempts: int
    ) -> bool:
        self._raise_failure()
        key = (episode_id, kind, chat_id)
        delivery = self._deliveries.get(key)
        if delivery is None or delivery.status != "pending":
            return False
        self._deliveries[key] = replace(
            delivery, status="failed", last_error=error, attempts=attempts
        )
        return True

    async def mark_retry(
        self,
        episode_id: str,
        kind: MediaKind,
        chat_id: int,
        attempts: int,
        next_attempt_at: datetime,
        error: str,
    ) -> bool:
        self._raise_failure()
        key = (episode_id, kind, chat_id)
        delivery = self._deliveries.get(key)
        if delivery is None or delivery.status != "pending":
            return False
        self._deliveries[key] = replace(
            delivery, attempts=attempts, next_attempt_at=next_attempt_at, last_error=error
        )
        return True

    async def cancel_pending_deliveries(self) -> int:
        self._raise_failure()
        cancelled = 0
        for key, delivery in self._deliveries.items():
            if delivery.status == "pending":
                self._deliveries[key] = replace(delivery, status="cancelled")
                cancelled += 1
        return cancelled

    async def cancel_episode_deliveries(self, episode_id: str) -> int:
        """Отмена pending-доставок одного эпизода (как в PostgreSQL-версии)."""
        self._raise_failure()
        cancelled = 0
        for key, delivery in self._deliveries.items():
            if key[0] == episode_id and delivery.status == "pending":
                self._deliveries[key] = replace(delivery, status="cancelled")
                cancelled += 1
        return cancelled

    # --- Очистка ---

    async def cleanup(self, retention_days: int) -> int:
        self._raise_failure()
        before = self._clock() - timedelta(days=retention_days)
        stale_receipt_ids = [
            event_id
            for event_id, receipt in self._receipts.items()
            if receipt.processed_at < before
        ]
        for event_id in stale_receipt_ids:
            del self._receipts[event_id]
        stale_episode_ids = [
            episode_id
            for episode_id, episode in self._episodes.items()
            if episode.created_at < before
        ]
        for episode_id in stale_episode_ids:
            del self._episodes[episode_id]
            for key in [key for key in self._deliveries if key[0] == episode_id]:
                del self._deliveries[key]
        return len(stale_receipt_ids) + len(stale_episode_ids)
