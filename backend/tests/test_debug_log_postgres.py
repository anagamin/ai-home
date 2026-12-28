"""Контрактные тесты PostgresDebugLogStore на реальном PostgreSQL (marker postgres).

Запускаются только при TEST_POSTGRES_DSN и БД с суффиксом `_test`.
Без TEST_POSTGRES_DSN модуль пропускается (обычный прогон pytest).
"""

from __future__ import annotations

import asyncio
import os
from urllib.parse import unquote, urlparse

import pytest
from conftest import make_settings
from debug_log_contract import CONTRACT_CHECKS, ContractClock

from ai_house.db import Database
from ai_house.debug_log import PostgresDebugLogStore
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


async def _drop_debug_tables(database: Database) -> None:
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        await connection.execute("DROP TABLE IF EXISTS voice_messages")
        await connection.execute("DROP TABLE IF EXISTS conversation_messages")
        await connection.execute("DROP TABLE IF EXISTS notification_events")
        await connection.execute("DROP TABLE IF EXISTS debug_logs")
        await connection.execute("DROP TABLE IF EXISTS schema_migrations")


async def _truncate_debug_logs(database: Database) -> None:
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        await connection.execute("TRUNCATE debug_logs RESTART IDENTITY")


async def _run_contract(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_debug_tables(database)
        applied = await apply_migrations(database)
        assert "0007_debug_logs" in applied
        store = PostgresDebugLogStore(database)
        for name, check in CONTRACT_CHECKS:
            await _truncate_debug_logs(database)
            clock = ContractClock()
            try:
                await check(store, clock)
            except Exception as exc:
                raise AssertionError(f"контрактный тест {name} упал: {exc}") from exc
    finally:
        try:
            await _drop_debug_tables(database)
        finally:
            await database.close()


def test_postgres_debug_log_store_contract() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_run_contract(dsn))
