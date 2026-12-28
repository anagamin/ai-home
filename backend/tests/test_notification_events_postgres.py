"""Контрактные тесты PostgresNotificationEventStore на реальном PostgreSQL (marker postgres).

Запускаются только при TEST_POSTGRES_DSN и БД с суффиксом `_test`.
Без TEST_POSTGRES_DSN модуль пропускается (обычный прогон pytest).
"""

from __future__ import annotations

import asyncio
import os
from urllib.parse import unquote, urlparse

import asyncpg
import pytest
from conftest import make_settings
from notification_event_store_contract import BASE, CONTRACT_CHECKS, ContractClock

from ai_house.db import Database
from ai_house.migrate import apply_migrations
from ai_house.notification_events import (
    PostgresNotificationEventStore,
    insert_notification_event,
)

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
        await connection.execute("DROP TABLE IF EXISTS notification_events")
        await connection.execute("DROP TABLE IF EXISTS voice_messages")
        await connection.execute("DROP TABLE IF EXISTS conversation_messages")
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


async def _truncate_notification_events(database: Database) -> None:
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        await connection.execute("TRUNCATE notification_events RESTART IDENTITY")


async def _run_contract(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)
        applied = await apply_migrations(database)
        assert "0012_notification_events" in applied
        store = PostgresNotificationEventStore(database)

        async def seed(**kwargs: object) -> None:
            pool = await database.get_pool()
            async with pool.acquire() as connection:
                await insert_notification_event(connection, **kwargs)  # type: ignore[arg-type]

        for name, check in CONTRACT_CHECKS:
            await _truncate_notification_events(database)
            clock = ContractClock()
            try:
                await check(store, clock, seed)
            except Exception as exc:
                raise AssertionError(f"контрактный тест {name} упал: {exc}") from exc

        await _truncate_notification_events(database)
        pool = await database.get_pool()
        async with pool.acquire() as connection:
            await insert_notification_event(
                connection,
                dedup_key="dedup",
                source="scenario",
                channel="telegram",
                text="Первый",
                occurred_at=BASE,
                delivered_at=BASE,
            )
            await insert_notification_event(
                connection,
                dedup_key="dedup",
                source="scenario",
                channel="telegram",
                text="Второй",
                occurred_at=BASE,
                delivered_at=BASE,
            )
            count = await connection.fetchval("SELECT count(*) FROM notification_events")
            assert count == 1
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "INSERT INTO notification_events "
                    "(dedup_key, source, channel, text, occurred_at, delivered_at) "
                    "VALUES ('bad', 'unknown', 'telegram', 'x', now(), now())"
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "INSERT INTO notification_events "
                    "(dedup_key, source, channel, text, occurred_at, delivered_at) "
                    "VALUES ('bad2', 'scenario', 'sms', 'x', now(), now())"
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "INSERT INTO notification_events "
                    "(dedup_key, source, channel, text, occurred_at, delivered_at) "
                    "VALUES ('bad3', 'scenario', 'telegram', '', now(), now())"
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "INSERT INTO notification_events "
                    "(dedup_key, source, channel, text, media_kind, occurred_at, delivered_at) "
                    "VALUES ('bad4', 'frigate', 'telegram', 'x', 'audio', now(), now())"
                )
    finally:
        try:
            await _drop_tables(database)
        finally:
            await database.close()


def test_postgres_notification_event_store_contract() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_run_contract(dsn))
