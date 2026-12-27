"""Постоянные состояния дома: реестр определений, хранилища и ошибки.

Ключи состояний фиксированы реестром STATE_DEFINITIONS — произвольные ключи
запрещены. Значения хранятся в таблице app_states (PostgreSQL, миграция
0001_app_states) либо в памяти (тесты/offline-запуски). Отсутствие обязательной
строки — честная ошибка (StatesUnavailableError), а не подмена значения false.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

import asyncpg

from ai_house.db import Database, DatabaseError, db_operation

logger = logging.getLogger(__name__)

WATCH_HOME = "watch_home"
ALICE_CONNECTED = "alice_connected"

StateValueType = Literal["boolean"]
StateValue = bool


@dataclass(frozen=True)
class StateDefinition:
    """Описание состояния из реестра: тип, заголовок и доступность для LLM."""

    key: str
    value_type: StateValueType
    title: str
    description: str
    llm_writable: bool


STATE_DEFINITIONS: Mapping[str, StateDefinition] = {
    WATCH_HOME: StateDefinition(
        key=WATCH_HOME,
        value_type="boolean",
        title="Слежение за домом",
        description=(
            "Уведомления в Telegram о людях, животных, птицах, машинах "
            "и других объектах, которые заметил Frigate"
        ),
        llm_writable=True,
    ),
    ALICE_CONNECTED: StateDefinition(
        key=ALICE_CONNECTED,
        value_type="boolean",
        title="Подключение к Алисе",
        description=(
            "Подключение к Bluetooth-колонке «Алиса»: включено — подключает колонку "
            "и разрешает голосовые уведомления, выключено — отключает колонку "
            "и пропускает голос"
        ),
        llm_writable=False,
    ),
}


@dataclass(frozen=True)
class HomeState:
    """Фактическое состояние из хранилища; title/description — в реестре."""

    key: str
    value: StateValue
    updated_at: datetime


class StateError(Exception):
    """Базовая ошибка хранилища состояний."""


class UnknownStateError(StateError):
    """Ключ отсутствует в реестре STATE_DEFINITIONS."""


class StatesUnavailableError(StateError):
    """Хранилище недоступно (БД не настроена/не отвечает) или повреждено."""


class StateStore(Protocol):
    """Хранилище состояний дома (PostgreSQL в продакшене, память в тестах)."""

    async def list_states(self) -> list[HomeState]: ...

    async def get_state(self, key: str) -> HomeState: ...

    async def set_boolean(self, key: str, value: bool) -> HomeState: ...


def _require_definition(key: str) -> StateDefinition:
    definition = STATE_DEFINITIONS.get(key)
    if definition is None:
        raise UnknownStateError(f"Неизвестное состояние: {key}")
    return definition


def _require_boolean_definition(key: str) -> StateDefinition:
    definition = _require_definition(key)
    if definition.value_type != "boolean":
        raise StateError(f"Состояние {key} не является boolean")
    return definition


_SELECT_ALL_SQL = "SELECT key, value, updated_at FROM app_states"
_SELECT_ONE_SQL = "SELECT key, value, updated_at FROM app_states WHERE key = $1"
_UPSERT_BOOLEAN_SQL = """
INSERT INTO app_states (key, value_type, value)
VALUES ($1, 'boolean', $2::jsonb)
ON CONFLICT (key) DO UPDATE
    SET value = EXCLUDED.value, updated_at = now()
RETURNING key, value, updated_at
"""


class PostgresStateStore:
    """Хранилище состояний в PostgreSQL (таблица app_states, параметризованный SQL).

    После записи возвращает фактическое значение из RETURNING. `updated_at` —
    datetime с таймзоной (UTC). Любые сбои БД — StatesUnavailableError.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    async def list_states(self) -> list[HomeState]:
        try:
            async with db_operation("чтение всех состояний"):
                pool = await self._database.get_pool()
                rows = {row["key"]: row for row in await pool.fetch(_SELECT_ALL_SQL)}
            missing = [key for key in STATE_DEFINITIONS if key not in rows]
            if missing:
                raise StatesUnavailableError(
                    "в хранилище отсутствуют обязательные состояния: " + ", ".join(missing)
                )
            # Неизвестные реестру строки БД игнорируются (обратная совместимость).
            return [self._row_to_state(rows[key], key) for key in STATE_DEFINITIONS]
        except DatabaseError as exc:
            raise StatesUnavailableError("Хранилище состояний недоступно") from exc

    async def get_state(self, key: str) -> HomeState:
        _require_definition(key)
        try:
            async with db_operation("чтение состояния"):
                pool = await self._database.get_pool()
                row = await pool.fetchrow(_SELECT_ONE_SQL, key)
            if row is None:
                raise StatesUnavailableError(f"обязательное состояние {key} отсутствует")
            return self._row_to_state(row, key)
        except DatabaseError as exc:
            raise StatesUnavailableError("Хранилище состояний недоступно") from exc

    async def set_boolean(self, key: str, value: bool) -> HomeState:
        _require_boolean_definition(key)
        try:
            async with db_operation("запись состояния"):
                pool = await self._database.get_pool()
                row = await pool.fetchrow(_UPSERT_BOOLEAN_SQL, key, json.dumps(value))
            if row is None:
                raise StatesUnavailableError(f"запись состояния {key} не выполнена")
            return self._row_to_state(row, key)
        except DatabaseError as exc:
            raise StatesUnavailableError("Хранилище состояний недоступно") from exc

    @staticmethod
    def _row_to_state(row: asyncpg.Record, key: str) -> HomeState:
        raw = row["value"]
        try:
            value = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            value = None
        updated_at = row["updated_at"]
        if not isinstance(value, bool) or not isinstance(updated_at, datetime):
            raise StatesUnavailableError(f"некорректная строка состояния {key}")
        if updated_at.tzinfo is None:
            raise StatesUnavailableError(f"некорректное время состояния {key}")
        return HomeState(key=key, value=value, updated_at=updated_at)


class InMemoryStateStore:
    """Хранилище состояний в памяти — для тестов и offline-запусков. Не для продакшена.

    Семантика повторяет PostgreSQL: чтение отсутствующего обязательного
    состояния — StatesUnavailableError (не подмена false), set_boolean создаёт
    или обновляет строку. `failure` имитирует сбой БД: поднимается из каждой
    операции (используйте экземпляр StateError, например StatesUnavailableError).
    """

    def __init__(
        self,
        values: Mapping[str, bool] | None = None,
        *,
        failure: StateError | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        unknown = set(values or {}) - set(STATE_DEFINITIONS)
        if unknown:
            raise UnknownStateError(f"Неизвестные состояния: {', '.join(sorted(unknown))}")
        self._values: dict[str, bool] = dict(values or {})
        self._failure = failure
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._updated_at: dict[str, datetime] = {key: self._clock() for key in self._values}

    def _raise_failure(self) -> None:
        if self._failure is not None:
            raise self._failure

    def _state(self, key: str) -> HomeState:
        return HomeState(key=key, value=self._values[key], updated_at=self._updated_at[key])

    async def list_states(self) -> list[HomeState]:
        self._raise_failure()
        missing = [key for key in STATE_DEFINITIONS if key not in self._values]
        if missing:
            raise StatesUnavailableError(
                "в хранилище отсутствуют обязательные состояния: " + ", ".join(missing)
            )
        return [self._state(key) for key in STATE_DEFINITIONS]

    async def get_state(self, key: str) -> HomeState:
        self._raise_failure()
        _require_definition(key)
        if key not in self._values:
            raise StatesUnavailableError(f"обязательное состояние {key} отсутствует")
        return self._state(key)

    async def set_boolean(self, key: str, value: bool) -> HomeState:
        self._raise_failure()
        _require_boolean_definition(key)
        self._values[key] = value
        self._updated_at[key] = self._clock()
        return self._state(key)
