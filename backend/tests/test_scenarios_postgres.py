"""Контрактные тесты PostgresScenarioStore на реальном PostgreSQL (marker postgres).

Запускаются только при TEST_POSTGRES_DSN и БД с суффиксом `_test`.
Без TEST_POSTGRES_DSN модуль пропускается (обычный прогон pytest).
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from urllib.parse import unquote, urlparse

import asyncpg
import pytest
from conftest import make_settings
from scenario_store_contract import (
    CONTRACT_CHECKS,
    ContractClock,
    check_delivery_notification_events,
)

from ai_house.db import Database
from ai_house.migrate import apply_migrations, load_migrations
from ai_house.notification_events import PostgresNotificationEventStore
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
        await connection.execute("DROP TABLE IF EXISTS voice_messages")
        await connection.execute("DROP TABLE IF EXISTS conversation_messages")
        await connection.execute("DROP TABLE IF EXISTS notification_events")
        await connection.execute("DROP TABLE IF EXISTS debug_logs")
        await connection.execute("DROP TABLE IF EXISTS schema_migrations")
        await connection.execute("DROP TABLE IF EXISTS app_states")


async def _truncate_scenario_tables(database: Database) -> None:
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        await connection.execute(
            "TRUNCATE camera_scenario_deliveries, camera_scenario_incidents, camera_scenarios, "
            "notification_events RESTART IDENTITY"
        )


async def _run_contract(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)
        applied = await apply_migrations(database)
        assert "0006_camera_scenarios" in applied
        assert "0008_voice_delivery_channels" in applied
        assert "0009_alice_connection_state" in applied
        assert "0012_notification_events" in applied
        store = PostgresScenarioStore(database)
        for name, check in CONTRACT_CHECKS:
            await _truncate_scenario_tables(database)
            clock = ContractClock()
            try:
                await check(store, clock)
            except Exception as exc:
                raise AssertionError(f"контрактный тест {name} упал: {exc}") from exc
        await _truncate_scenario_tables(database)
        clock = ContractClock()
        try:
            await check_delivery_notification_events(
                store, PostgresNotificationEventStore(database), clock
            )
        except Exception as exc:
            raise AssertionError(
                f"контрактный тест delivery_notification_events упал: {exc}"
            ) from exc
    finally:
        try:
            await _drop_tables(database)
        finally:
            await database.close()


def test_postgres_scenario_store_contract() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_run_contract(dsn))


async def _apply_only(database: Database, versions: list[str]) -> None:
    migrations = load_migrations()
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        for version in versions:
            await connection.execute(migrations[version])


async def _run_migration_0008_on_existing(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)
        await _apply_only(
            database,
            [
                "0001_app_states",
                "0002_frigate_notifications",
                "0003_delivery_status_default",
                "0004_notification_episodes",
                "0005_episode_safety",
                "0006_camera_scenarios",
                "0007_debug_logs",
            ],
        )
        pool = await database.get_pool()
        notify_id = uuid.uuid4()
        counter_id = uuid.uuid4()
        incident_id = uuid.uuid4()
        async with pool.acquire() as connection:
            await connection.execute(
                "INSERT INTO camera_scenarios "
                "(id, name, camera, zone, labels, dwell_seconds, cooldown_seconds, action) "
                "VALUES ($1, 'notify', 'living_room', 'indoor', ARRAY['person'], 10, 0, 'notify')",
                notify_id,
            )
            await connection.execute(
                "INSERT INTO camera_scenarios "
                "(id, name, camera, zone, labels, dwell_seconds, cooldown_seconds, action) "
                "VALUES ($1, 'counter', 'living_room', 'indoor', ARRAY['person'], 10, 0, $2)",
                counter_id,
                "counter",
            )
            await connection.execute(
                "INSERT INTO camera_scenario_incidents "
                "(id, scenario_id, scenario_version, event_id, camera, zone, label, "
                "first_seen_at, last_seen_at, status) "
                "VALUES ($1, $2, 1, 'evt-old', 'living_room', 'indoor', 'person', "
                "now(), now(), 'confirmed')",
                incident_id,
                notify_id,
            )
            await connection.execute(
                "INSERT INTO camera_scenario_deliveries (incident_id, channel, chat_id) "
                "VALUES ($1, 'telegram', 111)",
                incident_id,
            )

        await _apply_only(
            database,
            ["0008_voice_delivery_channels", "0009_alice_connection_state"],
        )
        async with pool.acquire() as connection:
            channels_notify = await connection.fetchval(
                "SELECT delivery_channels FROM camera_scenarios WHERE id = $1", notify_id
            )
            channels_counter = await connection.fetchval(
                "SELECT delivery_channels FROM camera_scenarios WHERE id = $1", counter_id
            )
            assert channels_notify == ["telegram"]
            assert channels_counter == []

            existing = await connection.fetchrow(
                "SELECT id, channel, chat_id, status FROM camera_scenario_deliveries "
                "WHERE incident_id = $1",
                incident_id,
            )
            assert existing is not None
            assert isinstance(existing["id"], uuid.UUID)
            assert existing["channel"] == "telegram"
            assert existing["chat_id"] == 111
            assert existing["status"] == "pending"

            await connection.execute(
                "INSERT INTO camera_scenario_deliveries (id, incident_id, channel, chat_id) "
                "VALUES ($1, $2, 'voice', NULL)",
                uuid.uuid4(),
                incident_id,
            )
            with pytest.raises(asyncpg.UniqueViolationError):
                await connection.execute(
                    "INSERT INTO camera_scenario_deliveries (incident_id, channel, chat_id) "
                    "VALUES ($1, 'voice', NULL)",
                    incident_id,
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "INSERT INTO camera_scenario_deliveries (incident_id, channel, chat_id) "
                    "VALUES ($1, 'voice', 111)",
                    incident_id,
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "INSERT INTO camera_scenario_deliveries (incident_id, channel, chat_id) "
                    "VALUES ($1, 'telegram', NULL)",
                    incident_id,
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "UPDATE camera_scenarios SET delivery_channels = ARRAY['sms'] WHERE id = $1",
                    notify_id,
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    "UPDATE camera_scenarios SET delivery_channels = '{}'::text[] WHERE id = $1",
                    notify_id,
                )
            alice_value = await connection.fetchval(
                "SELECT value FROM app_states WHERE key = 'alice_connected'"
            )
            assert alice_value is not None
            parsed_alice = json.loads(alice_value) if isinstance(alice_value, str) else alice_value
            assert parsed_alice is False
    finally:
        try:
            await _drop_tables(database)
        finally:
            await database.close()


def test_postgres_migration_0008_upgrades_existing_data() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_run_migration_0008_on_existing(dsn))
