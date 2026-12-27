"""Контрактные тесты PostgresScenarioStore на реальном PostgreSQL (marker postgres).

Запускаются только при TEST_POSTGRES_DSN и БД с суффиксом `_test`.
Без TEST_POSTGRES_DSN модуль пропускается (обычный прогон pytest).
"""

from __future__ import annotations

import asyncio
import os
from urllib.parse import unquote, urlparse

import pytest
from conftest import make_settings
from scenario_store_contract import CONTRACT_CHECKS, ContractClock

from ai_house.db import Database
from ai_house.migrate import apply_migrations
from ai_house.scenarios import PostgresScenarioStore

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


async def _truncate_scenario_tables(database: Database) -> None:
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        await connection.execute(
            "TRUNCATE camera_scenario_deliveries, camera_scenario_incidents, camera_scenarios"
        )


async def _run_contract(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)
        applied = await apply_migrations(database)
        assert "0006_camera_scenarios" in applied
        store = PostgresScenarioStore(database)
        for name, check in CONTRACT_CHECKS:
            await _truncate_scenario_tables(database)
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


def test_postgres_scenario_store_contract() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_run_contract(dsn))
