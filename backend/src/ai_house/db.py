"""Подключение к PostgreSQL: ленивый пул asyncpg и типизированные ошибки БД.

Пул создаётся по первому обращению, а не при старте приложения: пустой
POSTGRES_PASSWORD означает «БД не настроена» — операции возвращают
DatabaseError, приложение продолжает работать. Пароль и параметры подключения
не попадают в сообщения исключений и логи.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg

from ai_house.config import Settings

logger = logging.getLogger(__name__)

_POOL_MIN_SIZE = 1
_POOL_MAX_SIZE = 5


class DatabaseError(Exception):
    """Базовая ошибка БД. Пароль и параметры подключения в сообщение не попадают."""


class DatabaseUnavailableError(DatabaseError):
    """БД недоступна: нет соединения, таймаут или сбой запроса."""


class DatabaseNotConfiguredError(DatabaseUnavailableError):
    """БД не настроена: POSTGRES_PASSWORD пуст."""


class Database:
    """Ленивый пул соединений asyncpg поверх настроек Settings.

    Сбой создания пула не «залипает»: `_pool` остаётся None, следующий вызов
    `get_pool` попытается подключиться снова.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pool: asyncpg.Pool | None = None
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        """True, если БД настроена (POSTGRES_PASSWORD непуст)."""
        return bool(self._settings.postgres_password)

    async def get_pool(self) -> asyncpg.Pool:
        """Возвращает пул, создавая его при первом обращении.

        Не настроена → DatabaseNotConfiguredError; сбой подключения →
        DatabaseUnavailableError (без деталей DSN и пароля).
        """
        if not self.configured:
            raise DatabaseNotConfiguredError("БД не настроена: POSTGRES_PASSWORD пуст")
        if self._pool is None:
            async with self._lock:
                if self._pool is None:
                    self._pool = await self._create_pool()
        return self._pool

    async def close(self) -> None:
        """Закрывает пул, если он был создан (идемпотентно)."""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def _create_pool(self) -> asyncpg.Pool:
        # Подключение kwargs, а не DSN-строкой: пароль не собирается в URL
        # и не может попасть в логи/исключения.
        try:
            return await asyncpg.create_pool(
                host=self._settings.postgres_host,
                port=self._settings.postgres_port,
                user=self._settings.postgres_user,
                password=self._settings.postgres_password,
                database=self._settings.postgres_db,
                command_timeout=self._settings.postgres_command_timeout_seconds,
                timeout=self._settings.postgres_command_timeout_seconds,
                min_size=_POOL_MIN_SIZE,
                max_size=_POOL_MAX_SIZE,
            )
        except Exception as exc:  # в лог — только тип ошибки, без параметров подключения
            logger.warning("Не удалось создать пул подключений БД (%s)", type(exc).__name__)
            raise DatabaseUnavailableError("не удалось подключиться к PostgreSQL") from exc


@asynccontextmanager
async def db_operation(description: str) -> AsyncIterator[None]:
    """Оборачивает операции с БД: сбои asyncpg/сети → DatabaseUnavailableError.

    DatabaseError проходит без преобразования. Описание операции — безопасная
    строка без параметров запроса.
    """
    try:
        yield
    except DatabaseError:
        raise
    except (OSError, asyncpg.PostgresError, TimeoutError) as exc:
        logger.warning("Сбой операции БД: %s (%s)", description, type(exc).__name__)
        raise DatabaseUnavailableError(f"операция БД не удалась: {description}") from exc
