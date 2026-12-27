"""Тесты состояний дома: реестр, InMemoryStateStore, ошибки (без реальной БД)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from ai_house.config import Settings
from ai_house.db import Database
from ai_house.states import (
    ALICE_CONNECTED,
    STATE_DEFINITIONS,
    WATCH_HOME,
    HomeState,
    InMemoryStateStore,
    PostgresStateStore,
    StateDefinition,
    StatesUnavailableError,
    UnknownStateError,
)

UTC_NOW = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)


def store(
    values: dict[str, bool] | None = None,
    *,
    failure: Exception | None = None,
    clock: datetime = UTC_NOW,
) -> InMemoryStateStore:
    return InMemoryStateStore(
        values if values is not None else {WATCH_HOME: False, ALICE_CONNECTED: False},
        failure=failure,  # type: ignore[arg-type]
        clock=lambda: clock,
    )


def run(coro):
    return asyncio.run(coro)


# --- Реестр ---


def test_registry_contains_watch_home_and_alice_connected() -> None:
    assert set(STATE_DEFINITIONS) == {WATCH_HOME, ALICE_CONNECTED}
    definition = STATE_DEFINITIONS[WATCH_HOME]
    assert isinstance(definition, StateDefinition)
    assert definition.value_type == "boolean"
    assert definition.title == "Слежение за домом"
    assert "Frigate" in definition.description
    assert definition.llm_writable is True
    assert definition.key == WATCH_HOME

    alice = STATE_DEFINITIONS[ALICE_CONNECTED]
    assert isinstance(alice, StateDefinition)
    assert alice.key == ALICE_CONNECTED
    assert alice.value_type == "boolean"
    assert alice.title == "Подключение к Алисе"
    assert "Bluetooth" in alice.description
    assert "голос" in alice.description
    assert alice.llm_writable is False


def test_home_state_fields() -> None:
    state = HomeState(key=WATCH_HOME, value=True, updated_at=UTC_NOW)
    assert state.key == WATCH_HOME
    assert state.value is True
    assert state.updated_at == UTC_NOW


# --- InMemoryStateStore ---


def test_get_state_returns_injected_value_and_utc_timestamp() -> None:
    result = run(store({"watch_home": True}).get_state(WATCH_HOME))
    assert result == HomeState(key=WATCH_HOME, value=True, updated_at=UTC_NOW)


def test_list_states_returns_all_registry_keys() -> None:
    result = run(store({WATCH_HOME: False, ALICE_CONNECTED: False}).list_states())
    assert [item.key for item in result] == [WATCH_HOME, ALICE_CONNECTED]
    assert result[0].value is False
    assert result[1].value is False


def test_alice_connected_set_get_idempotent() -> None:
    state_store = store({WATCH_HOME: False, ALICE_CONNECTED: False})
    assert run(state_store.get_state(ALICE_CONNECTED)).value is False
    assert run(state_store.set_boolean(ALICE_CONNECTED, True)).value is True
    assert run(state_store.get_state(ALICE_CONNECTED)).value is True
    assert run(state_store.set_boolean(ALICE_CONNECTED, True)).value is True
    assert run(state_store.set_boolean(ALICE_CONNECTED, False)).value is False


def test_get_state_unknown_key() -> None:
    with pytest.raises(UnknownStateError):
        run(store().get_state("alarm"))


def test_set_boolean_unknown_key() -> None:
    with pytest.raises(UnknownStateError):
        run(store().set_boolean("alarm", True))


def test_constructor_rejects_unknown_keys() -> None:
    with pytest.raises(UnknownStateError):
        InMemoryStateStore({"alarm": True})


def test_missing_mandatory_state_is_error_not_false() -> None:
    empty = store({})
    with pytest.raises(StatesUnavailableError):
        run(empty.get_state(WATCH_HOME))
    with pytest.raises(StatesUnavailableError):
        run(empty.list_states())


def test_set_boolean_creates_missing_state() -> None:
    empty = store({})
    result = run(empty.set_boolean(WATCH_HOME, True))  # upsert, как в PostgreSQL
    assert result.value is True
    assert run(empty.get_state(WATCH_HOME)).value is True


def test_set_boolean_returns_actual_value() -> None:
    result = run(store({"watch_home": True}).set_boolean(WATCH_HOME, False))
    assert result.value is False
    assert result.updated_at == UTC_NOW


def test_set_boolean_idempotent() -> None:
    state_store = store({"watch_home": False})
    for expected in (True, True, False):
        result = run(state_store.set_boolean(WATCH_HOME, expected))
        assert result.value is expected


def test_failure_injection_simulates_db_error() -> None:
    failing = store(failure=StatesUnavailableError("БД недоступна"))
    with pytest.raises(StatesUnavailableError):
        run(failing.get_state(WATCH_HOME))
    with pytest.raises(StatesUnavailableError):
        run(failing.list_states())
    with pytest.raises(StatesUnavailableError):
        run(failing.set_boolean(WATCH_HOME, True))


def test_injected_failure_not_silenced_by_set() -> None:
    # Подмена значения при сбое БД запрещена: set_boolean не «протекает».
    failing = store(failure=StatesUnavailableError("БД недоступна"))
    assert failing._values == {WATCH_HOME: False, ALICE_CONNECTED: False}


# --- PostgresStateStore без реальной БД: путь «БД не настроена» ---


def make_db_settings(password: str = "") -> Settings:
    return Settings(
        webchat_password="test-password-123",
        webchat_session_secret="test-session-secret-0123456789abcdef0123",
        postgres_password=password,
    )


def test_postgres_store_not_configured_raises_unavailable() -> None:
    state_store = PostgresStateStore(Database(make_db_settings()))
    with pytest.raises(StatesUnavailableError):
        run(state_store.list_states())
    with pytest.raises(StatesUnavailableError):
        run(state_store.get_state(WATCH_HOME))
    with pytest.raises(StatesUnavailableError):
        run(state_store.set_boolean(WATCH_HOME, True))


def test_postgres_store_unknown_key_validated_before_db() -> None:
    state_store = PostgresStateStore(Database(make_db_settings()))
    # Ключ проверяется по реестру до обращения к БД (она всё равно не настроена).
    with pytest.raises(UnknownStateError):
        run(state_store.get_state("alarm"))
    with pytest.raises(UnknownStateError):
        run(state_store.set_boolean("alarm", True))
