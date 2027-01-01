"""Контрактные тесты PostgresEggStore на реальном PostgreSQL (marker postgres).

Запускаются только при TEST_POSTGRES_DSN и БД с суффиксом `_test`.
Без TEST_POSTGRES_DSN модуль пропускается (обычный прогон pytest).
ВНИМАНИЕ: тест пересоздаёт (DROP/CREATE) все таблицы в указанной `_test`-БД —
не запускать параллельно с другими тестами на той же БД.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC
from urllib.parse import unquote, urlparse

import pytest
from conftest import make_settings
from egg_store_contract import CONTRACT_CHECKS, ContractClock

from ai_house.db import Database
from ai_house.eggs import PostgresEggStore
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
    # Пересоздаёт все таблицы в _test-БД (не запускать параллельно на той же БД).
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        for table in (
            "coop_lay_events",
            "coop_collections",
            "coop_egg_state",
            "coop_egg_counts",
            "coop_visits",
            "coop_daily_stats",
            "camera_scenario_deliveries",
            "camera_scenario_incidents",
            "camera_scenarios",
            "frigate_media_deliveries",
            "frigate_event_episodes",
            "frigate_notification_deliveries",
            "frigate_notification_cursor",
            "frigate_event_receipts",
            "voice_messages",
            "conversation_messages",
            "notification_events",
            "debug_logs",
            "voice_command_runs",
            "schema_migrations",
            "app_states",
        ):
            await connection.execute(f"DROP TABLE IF EXISTS {table}")


async def _reset_egg_tables(database: Database) -> None:
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        await connection.execute(
            "TRUNCATE coop_lay_events, coop_collections, coop_egg_state, "
            "coop_egg_counts, coop_visits, coop_daily_stats RESTART IDENTITY"
        )
        await connection.execute(
            "INSERT INTO coop_egg_state (id, day) VALUES (1, CURRENT_DATE) "
            "ON CONFLICT (id) DO NOTHING"
        )


async def _run_contract(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)
        applied = await apply_migrations(database)
        assert "0014_eggs" in applied
        store = PostgresEggStore(database, house_timezone=UTC)
        for name, check in CONTRACT_CHECKS:
            await _reset_egg_tables(database)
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


def test_postgres_egg_store_contract() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_run_contract(dsn))
