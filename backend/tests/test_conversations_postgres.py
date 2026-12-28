"""Контрактные тесты PostgresConversationStore на реальном PostgreSQL (marker postgres).

Запускаются только при TEST_POSTGRES_DSN и БД с суффиксом `_test`.
Без TEST_POSTGRES_DSN модуль пропускается (обычный прогон pytest).
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote, urlparse

import pytest
from conftest import make_settings
from conversation_store_contract import BASE, CONTRACT_CHECKS, ContractClock

from ai_house.conversations import MAIN_CONVERSATION_KEY, PostgresConversationStore
from ai_house.db import Database
from ai_house.migrate import apply_migrations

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
        await connection.execute("DROP TABLE IF EXISTS voice_messages")
        await connection.execute("DROP TABLE IF EXISTS conversation_messages")
        await connection.execute("DROP TABLE IF EXISTS notification_events")
        await connection.execute("DROP TABLE IF EXISTS camera_scenario_deliveries")
        await connection.execute("DROP TABLE IF EXISTS camera_scenario_incidents")
        await connection.execute("DROP TABLE IF EXISTS camera_scenarios")
        await connection.execute("DROP TABLE IF EXISTS frigate_media_deliveries")
        await connection.execute("DROP TABLE IF EXISTS frigate_event_episodes")
        await connection.execute("DROP TABLE IF EXISTS frigate_notification_deliveries")
        await connection.execute("DROP TABLE IF EXISTS frigate_notification_cursor")
        await connection.execute("DROP TABLE IF EXISTS frigate_event_receipts")
        await connection.execute("DROP TABLE IF EXISTS debug_logs")
        await connection.execute("DROP TABLE IF EXISTS schema_migrations")
        await connection.execute("DROP TABLE IF EXISTS app_states")


async def _truncate_conversation_messages(database: Database) -> None:
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        await connection.execute("TRUNCATE conversation_messages RESTART IDENTITY")


async def _run_contract(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)
        applied = await apply_migrations(database)
        assert "0011_conversation_messages" in applied
        store = PostgresConversationStore(database)
        for name, check in CONTRACT_CHECKS:
            await _truncate_conversation_messages(database)
            clock = ContractClock()
            try:
                await check(store, clock)
            except Exception as exc:
                raise AssertionError(f"контрактный тест {name} упал: {exc}") from exc
    finally:
        try:
            await _drop_tables(database)
        finally:
            await database.close()


def test_postgres_conversation_store_contract() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_run_contract(dsn))


async def _run_shared_between_instances(dsn: str) -> None:
    first_database = Database(_settings_from_dsn(dsn))
    second_database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(first_database)
        applied = await apply_migrations(first_database)
        assert "0011_conversation_messages" in applied
        first = PostgresConversationStore(first_database)
        second = PostgresConversationStore(second_database)
        now = BASE
        await first.append_exchange(MAIN_CONVERSATION_KEY, "из веба", "ответ веба", now)
        assert await second.get(MAIN_CONVERSATION_KEY, now) == [
            {"role": "user", "content": "из веба"},
            {"role": "assistant", "content": "ответ веба"},
        ]
        later = now + timedelta(seconds=1)
        await second.append_exchange(MAIN_CONVERSATION_KEY, "из телеги", "ответ телеги", later)
        assert await first.get(MAIN_CONVERSATION_KEY, later) == [
            {"role": "user", "content": "из веба"},
            {"role": "assistant", "content": "ответ веба"},
            {"role": "user", "content": "из телеги"},
            {"role": "assistant", "content": "ответ телеги"},
        ]
        concurrent_now = now + timedelta(seconds=2)
        await asyncio.gather(
            first.append_exchange(MAIN_CONVERSATION_KEY, "пара 1", "ответ 1", concurrent_now),
            second.append_exchange(MAIN_CONVERSATION_KEY, "пара 2", "ответ 2", concurrent_now),
        )
        messages = await first.get(MAIN_CONVERSATION_KEY, concurrent_now)
        assert len(messages) == 8
        assert [message["role"] for message in messages] == ["user", "assistant"] * 4
        for index in range(0, len(messages), 2):
            number = messages[index]["content"].split()[-1]
            assert messages[index + 1]["content"] == f"ответ {number}"
    finally:
        try:
            await _drop_tables(first_database)
        finally:
            await first_database.close()
            await second_database.close()


def test_postgres_conversation_store_shared_between_instances() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_run_shared_between_instances(dsn))


async def _run_cleanup_validation(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)
        await apply_migrations(database)
        store = PostgresConversationStore(database)
        with pytest.raises(ValueError):
            await store.cleanup(0, datetime.now(tz=UTC))
    finally:
        try:
            await _drop_tables(database)
        finally:
            await database.close()


def test_postgres_conversation_store_cleanup_validation() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_run_cleanup_validation(dsn))
