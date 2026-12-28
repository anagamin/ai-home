"""История диалогов: асинхронный контракт хранилища, память и PostgreSQL.

Хранилище отдаёт только финальные реплики user/assistant (без tool-сообщений):
последние ``max_messages`` сообщений за TTL 24 часа. В продакшене используется
``PostgresConversationStore`` (миграция 0011_conversation_messages); общая
история webchat и Telegram — ключ ``main``. ``InMemoryConversationStore`` —
только для тестов и явной инъекции.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from ai_house.db import Database, db_operation

MAIN_CONVERSATION_KEY = "main"
_MAX_MESSAGES = 12  # последние user/assistant-сообщения на диалог
_MAX_CONVERSATIONS = 200
_TTL_SECONDS = 24 * 3600.0


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class ConversationStore(Protocol):
    """Асинхронное хранилище истории диалогов (PostgreSQL в продакшене)."""

    async def get(self, conversation_key: str, now: datetime) -> list[dict[str, str]]: ...

    async def append_exchange(
        self,
        conversation_key: str,
        user_text: str,
        assistant_reply: str,
        now: datetime,
    ) -> None: ...

    async def cleanup(self, retention_days: int, now: datetime) -> int: ...


@dataclass(frozen=True)
class _StoredMessage:
    role: str
    content: str
    created_at: datetime


class InMemoryConversationStore:
    """Хранит последние сообщения user/assistant в памяти процесса.

    Только финальные реплики (без tool-сообщений). Ограничения: ``max_messages``
    на диалог, ``max_conversations`` диалогов с вытеснением давно не используемых,
    TTL ``ttl_seconds``. Не для продакшена — только тесты и явная инъекция.
    """

    def __init__(
        self,
        *,
        max_messages: int = _MAX_MESSAGES,
        max_conversations: int = _MAX_CONVERSATIONS,
        ttl_seconds: float = _TTL_SECONDS,
    ) -> None:
        self._max_messages = max_messages
        self._max_conversations = max_conversations
        self._ttl = timedelta(seconds=ttl_seconds)
        self._conversations: OrderedDict[str, list[_StoredMessage]] = OrderedDict()

    async def get(self, conversation_key: str, now: datetime) -> list[dict[str, str]]:
        """Сообщения диалога (копия); неизвестный или просроченный — пустой список."""
        messages = self._conversations.get(conversation_key)
        if messages is None:
            return []
        cutoff = _normalize_utc(now) - self._ttl
        fresh = [message for message in messages if message.created_at > cutoff]
        if not fresh:
            # Просроченные сообщения не храним: удаляем диалог из памяти.
            del self._conversations[conversation_key]
            return []
        if len(fresh) != len(messages):
            self._conversations[conversation_key] = fresh
        self._conversations.move_to_end(conversation_key)
        return [
            {"role": message.role, "content": message.content}
            for message in fresh[-self._max_messages :]
        ]

    async def append_exchange(
        self,
        conversation_key: str,
        user_text: str,
        assistant_reply: str,
        now: datetime,
    ) -> None:
        """Добавляет обмен user/assistant и вытесняет лишние диалоги (LRU)."""
        when = _normalize_utc(now)
        messages = list(self._conversations.get(conversation_key, ()))
        messages.append(_StoredMessage("user", user_text, when))
        messages.append(_StoredMessage("assistant", assistant_reply, when))
        if len(messages) > self._max_messages:
            messages = messages[-self._max_messages :]
        self._conversations[conversation_key] = messages
        self._conversations.move_to_end(conversation_key)
        while len(self._conversations) > self._max_conversations:
            self._conversations.popitem(last=False)

    async def cleanup(self, retention_days: int, now: datetime) -> int:
        """Удаляет сообщения старше retention_days; возвращает число удалённых."""
        if retention_days < 1:
            raise ValueError("retention_days должен быть положительным")
        cutoff = _normalize_utc(now) - timedelta(days=retention_days)
        removed = 0
        for conversation_key in list(self._conversations):
            messages = self._conversations[conversation_key]
            kept = [message for message in messages if message.created_at >= cutoff]
            removed += len(messages) - len(kept)
            if kept:
                self._conversations[conversation_key] = kept
            else:
                del self._conversations[conversation_key]
        return removed


_SELECT_HISTORY_SQL = """
SELECT role, content
FROM conversation_messages
WHERE conversation_key = $1
  AND created_at > $2::timestamptz - make_interval(hours => 24)
ORDER BY id DESC
LIMIT 12
"""
_LOCK_CONVERSATION_SQL = (
    "SELECT pg_advisory_xact_lock(hashtext('conversation_messages'), hashtext($1::text))"
)
_INSERT_MESSAGE_SQL = """
INSERT INTO conversation_messages (conversation_key, role, content, created_at)
VALUES ($1, $2, $3, $4)
"""
_CLEANUP_CONVERSATION_SQL = (
    "DELETE FROM conversation_messages "
    "WHERE created_at < $2::timestamptz - make_interval(days => $1)"
)


def _rowcount(status: str) -> int:
    try:
        return int(status.rsplit(" ", 1)[1])
    except (IndexError, ValueError):
        return 0


class PostgresConversationStore:
    """История диалогов в PostgreSQL (миграция 0011_conversation_messages)."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def get(self, conversation_key: str, now: datetime) -> list[dict[str, str]]:
        """Последние 12 сообщений ключа за 24 часа в хронологическом порядке."""
        normalized_now = _normalize_utc(now)
        async with db_operation("чтение истории диалога"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(_SELECT_HISTORY_SQL, conversation_key, normalized_now)
        return [
            {"role": str(row["role"]), "content": str(row["content"])} for row in reversed(rows)
        ]

    async def append_exchange(
        self,
        conversation_key: str,
        user_text: str,
        assistant_reply: str,
        now: datetime,
    ) -> None:
        """Атомарно добавляет пару user/assistant под advisory-блокировкой ключа."""
        normalized_now = _normalize_utc(now)
        async with db_operation("запись истории диалога"):
            pool = await self._database.get_pool()
            async with pool.acquire() as connection:
                async with connection.transaction():
                    await connection.execute(_LOCK_CONVERSATION_SQL, conversation_key)
                    await connection.execute(
                        _INSERT_MESSAGE_SQL,
                        conversation_key,
                        "user",
                        user_text,
                        normalized_now,
                    )
                    await connection.execute(
                        _INSERT_MESSAGE_SQL,
                        conversation_key,
                        "assistant",
                        assistant_reply,
                        normalized_now,
                    )

    async def cleanup(self, retention_days: int, now: datetime) -> int:
        """Удаляет сообщения старше retention_days; возвращает число удалённых строк."""
        if retention_days < 1:
            raise ValueError("retention_days должен быть положительным")
        normalized_now = _normalize_utc(now)
        async with db_operation("очистка истории диалога"):
            pool = await self._database.get_pool()
            status = await pool.execute(_CLEANUP_CONVERSATION_SQL, retention_days, normalized_now)
        return _rowcount(status)
