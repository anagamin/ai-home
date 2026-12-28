"""Интеграционные тесты состояний и миграций на реальном PostgreSQL (marker postgres).

Запускается только при заданном TEST_POSTGRES_DSN и только если имя БД
заканчивается на `_test` (защита от prod). Обычный `python -m pytest`
пропускает эти тесты. Сценарий: миграции → сохранение/чтение/идемпотентность
→ повторный запуск миграций → ошибка при несовпадении checksum.
"""

from __future__ import annotations

import asyncio
import os
from urllib.parse import unquote, urlparse

import pytest
from conftest import make_settings

from ai_house.db import Database, DatabaseError
from ai_house.migrate import MigrationError, apply_migrations
from ai_house.states import PostgresStateStore, UnknownStateError

pytestmark = pytest.mark.postgres


def _dsn_or_skip() -> str:
    dsn = os.environ.get("TEST_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("TEST_POSTGRES_DSN не задан — пропуск интеграционного теста PostgreSQL")
    parsed = urlparse(dsn)
    db_name = parsed.path.lstrip("/").split("?")[0]
    if not db_name.endswith("_test"):
        pytest.fail(
            f"Имя БД в TEST_POSTGRES_DSN должно заканчиваться на '_test' "
            f"(защита от prod): получено {db_name!r}"
        )
    return dsn


def _settings_from_dsn(dsn: str):
    parsed = urlparse(dsn)
    return make_settings(
        postgres_host=parsed.hostname or "localhost",
        postgres_port=parsed.port or 5432,
        postgres_db=parsed.path.lstrip("/").split("?")[0],
        postgres_user=unquote(parsed.username or "ai_house"),
        postgres_password=unquote(parsed.password or ""),
    )


async def _drop_tables(database: Database) -> None:
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        # В порядке зависимостей; frigate-таблицы чистим, чтобы сценарий
        # миграций не зависел от оставшихся данных других postgres-тестов.
        await connection.execute("DROP TABLE IF EXISTS camera_scenario_deliveries")
        await connection.execute("DROP TABLE IF EXISTS camera_scenario_incidents")
        await connection.execute("DROP TABLE IF EXISTS camera_scenarios")
        await connection.execute("DROP TABLE IF EXISTS frigate_media_deliveries")
        await connection.execute("DROP TABLE IF EXISTS frigate_event_episodes")
        await connection.execute("DROP TABLE IF EXISTS frigate_notification_deliveries")
        await connection.execute("DROP TABLE IF EXISTS frigate_notification_cursor")
        await connection.execute("DROP TABLE IF EXISTS frigate_event_receipts")
        await connection.execute("DROP TABLE IF EXISTS voice_messages")
        await connection.execute("DROP TABLE IF EXISTS conversation_messages")
        await connection.execute("DROP TABLE IF EXISTS notification_events")
        await connection.execute("DROP TABLE IF EXISTS debug_logs")
        await connection.execute("DROP TABLE IF EXISTS schema_migrations")
        await connection.execute("DROP TABLE IF EXISTS app_states")


def test_postgres_state_store_roundtrip() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_scenario(dsn))


async def _scenario(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)  # чистый старт для повторных запусков

        # Миграции применяются и создают сид-строку watch_home=false
        # (0002/0004 создают таблицы уведомлений Frigate — проверяются в test_notifications)
        applied = await apply_migrations(database)
        assert applied == [
            "0001_app_states",
            "0002_frigate_notifications",
            "0003_delivery_status_default",
            "0004_notification_episodes",
            "0005_episode_safety",
            "0006_camera_scenarios",
            "0007_debug_logs",
            "0008_voice_delivery_channels",
            "0009_alice_connection_state",
            "0011_conversation_messages",
        ]

        store = PostgresStateStore(database)

        # Начальное значение из сид-строки, updated_at — aware datetime (UTC)
        initial = await store.get_state("watch_home")
        assert initial.value is False
        assert initial.updated_at.tzinfo is not None

        # Запись возвращает фактическое значение; чтение подтверждает
        set_true = await store.set_boolean("watch_home", True)
        assert set_true.value is True
        assert set_true.updated_at.tzinfo is not None
        assert (await store.get_state("watch_home")).value is True

        # Идемпотентность: повторная запись того же значения
        again = await store.set_boolean("watch_home", True)
        assert again.value is True

        # Выключение
        set_false = await store.set_boolean("watch_home", False)
        assert set_false.value is False

        # Сид-строка alice_connected из миграции 0009
        alice = await store.get_state("alice_connected")
        assert alice.value is False

        # list_states перечисляет состояния реестра
        listed = await store.list_states()
        assert [item.key for item in listed] == ["watch_home", "alice_connected"]
        assert listed[0].value is False
        assert listed[1].value is False

        # Неизвестный ключ — по реестру, без запроса к БД
        with pytest.raises(UnknownStateError):
            await store.get_state("alarm")

        # Повторный запуск миграций — no-op (все версии уже применены)
        assert await apply_migrations(database) == []

        # Несовпадение checksum применённой миграции — ошибка
        pool = await database.get_pool()
        async with pool.acquire() as connection:
            await connection.execute("UPDATE schema_migrations SET checksum = 'wrong'")
        with pytest.raises(MigrationError):
            await apply_migrations(database)
    finally:
        try:
            await _drop_tables(database)
        finally:
            await database.close()


def test_database_error_has_no_password() -> None:
    # Подключение к несуществующему хосту: сообщение ошибки без пароля/DSN.
    dsn = _dsn_or_skip()
    password = unquote(urlparse(dsn).password or "")
    settings_override = make_settings(
        postgres_host="no-such-host.invalid",
        postgres_port=5432,
        postgres_db="ai_house_test",
        postgres_user="ai_house",
        postgres_password=password,
    )
    database = Database(settings_override)

    async def attempt() -> DatabaseError:
        try:
            await database.get_pool()
        except DatabaseError as exc:
            return exc
        raise AssertionError("ожидался DatabaseError")

    exc = asyncio.run(attempt())
    asyncio.run(database.close())
    assert password not in str(exc)
    assert "no-such-host.invalid" not in str(exc)
