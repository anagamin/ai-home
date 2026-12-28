"""Интеграционные тесты PostgresVoiceCommandRunStore (marker postgres).

Запускаются только с TEST_POSTGRES_DSN и БД с суффиксом `_test`.
Без TEST_POSTGRES_DSN тесты пропускаются (Windows/CI без PostgreSQL).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from urllib.parse import unquote, urlparse

import asyncpg
import pytest
from conftest import make_settings
from voice_command_run_store_contract import CONTRACT_CHECKS, ContractClock, make_run

from ai_house.db import Database
from ai_house.migrate import apply_migrations
from ai_house.voice_command_runs import PostgresVoiceCommandRunStore

pytestmark = pytest.mark.postgres


def _dsn_or_skip() -> str:
    dsn = os.environ.get("TEST_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("TEST_POSTGRES_DSN не задан - пропуск интеграционных тестов PostgreSQL")
    parsed = urlparse(dsn)
    db_name = parsed.path.lstrip("/").split("?")[0]
    if not db_name.endswith("_test"):
        pytest.fail(
            f"БД в TEST_POSTGRES_DSN должна заканчиваться на '_test' "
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
        await connection.execute("DROP TABLE IF EXISTS voice_command_runs")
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


async def _truncate_runs(database: Database) -> None:
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        await connection.execute("TRUNCATE voice_command_runs")


def _run_contract(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        asyncio.run(_drop_tables(database))
        applied = asyncio.run(apply_migrations(database))
        assert "0013_voice_command_runs" in applied
        store = PostgresVoiceCommandRunStore(database)
        for name, check in CONTRACT_CHECKS:
            asyncio.run(_truncate_runs(database))
            clock = ContractClock()
            try:
                asyncio.run(check(store, clock))
            except Exception as exc:
                raise AssertionError(f"контракт {name} упал: {exc}") from exc
    finally:
        try:
            asyncio.run(_drop_tables(database))
        finally:
            asyncio.run(database.close())


def test_postgres_voice_command_run_store_contract() -> None:
    _run_contract(_dsn_or_skip())


async def _check_constraints_and_shared(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    second_database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)
        applied = await apply_migrations(database)
        assert "0013_voice_command_runs" in applied
        store = PostgresVoiceCommandRunStore(database)
        other = PostgresVoiceCommandRunStore(second_database)
        await _truncate_runs(database)
        run = make_run()
        assert await store.add(run) is True
        assert await other.add(make_run(run_id=run.id)) is False
        stored = await other.get(run.id)
        assert stored is not None
        assert stored.latency_ms["stt_ms"] == 450.25
        pool = await database.get_pool()
        async with pool.acquire() as connection:
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "INSERT INTO voice_command_runs (id, source, status, wake_model, stt_model) "
                    "VALUES ($1, $2, $3, $4, $5)",
                    uuid.uuid4(),
                    "other",
                    "ok",
                    "nafanya",
                    "gigaam",
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "INSERT INTO voice_command_runs "
                    "(id, source, status, wake_model, stt_model, latency_ms) "
                    "VALUES ($1, 'file', 'error', 'nafanya', 'gigaam', '[]'::jsonb)",
                    uuid.uuid4(),
                )
            await connection.execute("TRUNCATE voice_command_runs")
    finally:
        try:
            await _drop_tables(database)
        finally:
            await second_database.close()
            await database.close()


def test_postgres_voice_command_runs_shared_and_constraints() -> None:
    asyncio.run(_check_constraints_and_shared(_dsn_or_skip()))
