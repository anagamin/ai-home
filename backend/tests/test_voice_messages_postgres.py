"""Контрактные тесты PostgresVoiceMessageStore на реальном PostgreSQL (marker postgres).

Запускаются только при TEST_POSTGRES_DSN и БД с суффиксом `_test`.
Без TEST_POSTGRES_DSN модуль пропускается (обычный прогон pytest).
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote, urlparse

import asyncpg
import pytest
from conftest import make_settings
from voice_message_store_contract import (
    BASE,
    CONTRACT_CHECKS,
    ContractClock,
    check_notification_event_on_sent,
)

from ai_house.db import Database
from ai_house.migrate import apply_migrations
from ai_house.notification_events import PostgresNotificationEventStore
from ai_house.voice_messages import PostgresVoiceMessageStore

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


async def _truncate_voice_messages(database: Database) -> None:
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        await connection.execute("TRUNCATE voice_messages, notification_events RESTART IDENTITY")


async def _run_contract(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)
        applied = await apply_migrations(database)
        assert "0010_voice_messages" in applied
        assert "0011_conversation_messages" in applied
        assert "0012_notification_events" in applied
        store = PostgresVoiceMessageStore(database)
        for name, check in CONTRACT_CHECKS:
            await _truncate_voice_messages(database)
            clock = ContractClock()
            try:
                await check(store, clock)
            except Exception as exc:
                raise AssertionError(f"контрактный тест {name} упал: {exc}") from exc
        await _truncate_voice_messages(database)
        try:
            await check_notification_event_on_sent(
                store, PostgresNotificationEventStore(database), ContractClock()
            )
        except Exception as exc:
            raise AssertionError(
                f"контрактный тест notification_event_on_sent упал: {exc}"
            ) from exc
    finally:
        try:
            await _drop_tables(database)
        finally:
            await database.close()


def test_postgres_voice_message_store_contract() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_run_contract(dsn))


async def _run_shared_between_instances(dsn: str) -> None:
    first_database = Database(_settings_from_dsn(dsn))
    second_database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(first_database)
        applied = await apply_migrations(first_database)
        assert "0010_voice_messages" in applied
        first = PostgresVoiceMessageStore(first_database)
        second = PostgresVoiceMessageStore(second_database)
        message = await first.enqueue("webchat", "Общее сообщение", BASE)
        due = await second.due_messages(BASE)
        assert [item.id for item in due] == [message.id]
        assert due[0].text == "Общее сообщение"
        retry_at = BASE + timedelta(seconds=5)
        assert await second.mark_message_retry(message.id, 1, retry_at, "voice_agent_unavailable")
        assert await first.due_messages(BASE) == []
        assert await first.mark_message_sent(message.id, retry_at) is True

        pool = await first_database.get_pool()
        async with pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT status, attempts, last_error, sent_at FROM voice_messages WHERE id = $1",
                message.id,
            )
            assert row is not None
            assert row["status"] == "sent"
            assert row["attempts"] == 1
            assert row["last_error"] is None
            assert row["sent_at"] == retry_at
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "INSERT INTO voice_messages (source, text) VALUES ($1, $2)",
                    "x" * 33,
                    "Текст",
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "INSERT INTO voice_messages (source, text) VALUES ($1, $2)",
                    "webchat",
                    "",
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "INSERT INTO voice_messages (source, text, status) VALUES ($1, $2, $3)",
                    "webchat",
                    "Текст",
                    "unknown",
                )
    finally:
        try:
            await _drop_tables(first_database)
        finally:
            await first_database.close()
            await second_database.close()


def test_postgres_voice_messages_shared_between_instances() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_run_shared_between_instances(dsn))


async def _run_cleanup_validation(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)
        await apply_migrations(database)
        store = PostgresVoiceMessageStore(database)
        with pytest.raises(ValueError):
            await store.cleanup(0, datetime.now(tz=UTC))
        # TEXT до 5000 символов принимается, миграция 0011 тоже на месте.
    finally:
        try:
            await _drop_tables(database)
        finally:
            await database.close()


def test_postgres_voice_messages_cleanup_validation() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_run_cleanup_validation(dsn))
