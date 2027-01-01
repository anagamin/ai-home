"""Тесты миграций: чистая логика планирования/checksum и загрузка SQL из пакета."""

from __future__ import annotations

import hashlib

import pytest

from ai_house.migrate import (
    MigrationError,
    load_migrations,
    migration_checksum,
    plan_migrations,
)

SQL_0001 = "CREATE TABLE IF NOT EXISTS t1 ();"
SQL_0002 = "CREATE TABLE IF NOT EXISTS t2 ();"


def test_checksum_is_sha256_of_sql() -> None:
    assert migration_checksum(SQL_0001) == hashlib.sha256(SQL_0001.encode()).hexdigest()
    # Разный SQL — разный checksum
    assert migration_checksum(SQL_0001) != migration_checksum(SQL_0002)


def test_plan_applies_all_when_db_empty() -> None:
    plan = plan_migrations({"0001": SQL_0001, "0002": SQL_0002}, {})
    assert [m.version for m in plan] == ["0001", "0002"]
    assert plan[0].sql == SQL_0001
    assert plan[0].checksum == migration_checksum(SQL_0001)


def test_plan_orders_lexicographically() -> None:
    plan = plan_migrations({"0010": SQL_0001, "0002": SQL_0002, "0001": SQL_0001}, {})
    assert [m.version for m in plan] == ["0001", "0002", "0010"]


def test_plan_skips_applied_with_matching_checksum() -> None:
    applied = {"0001": migration_checksum(SQL_0001)}
    plan = plan_migrations({"0001": SQL_0001, "0002": SQL_0002}, applied)
    assert [m.version for m in plan] == ["0002"]


def test_plan_nothing_to_apply() -> None:
    available = {"0001": SQL_0001}
    applied = {"0001": migration_checksum(SQL_0001)}
    assert plan_migrations(available, applied) == []


def test_plan_checksum_mismatch_raises() -> None:
    applied = {"0001": "deadbeef"}
    with pytest.raises(MigrationError, match="checksum"):
        plan_migrations({"0001": SQL_0001}, applied)


def test_plan_versions_in_db_missing_in_code_raises() -> None:
    applied = {"0002": migration_checksum(SQL_0002)}
    with pytest.raises(MigrationError, match="0002"):
        plan_migrations({"0001": SQL_0001}, applied)


# --- Загрузка SQL из пакета ---


def test_load_migrations_reads_package_dir() -> None:
    migrations = load_migrations()
    assert "0001_app_states" in migrations
    sql = migrations["0001_app_states"]
    assert "CREATE TABLE IF NOT EXISTS app_states" in sql
    # Сид-строка watch_home с значением false
    assert "'watch_home'" in sql
    assert "'false'::jsonb" in sql


def test_load_migrations_includes_frigate_notifications() -> None:
    migrations = load_migrations()
    assert "0002_frigate_notifications" in migrations
    sql = migrations["0002_frigate_notifications"]
    assert "CREATE TABLE IF NOT EXISTS frigate_event_receipts" in sql
    assert "CREATE TABLE IF NOT EXISTS frigate_notification_deliveries" in sql
    assert "CREATE TABLE IF NOT EXISTS frigate_notification_cursor" in sql
    # ограничения-статусы: решения и статы доставок
    assert "'queued','watch_disabled','stale','unsupported','false_positive'" in sql
    assert "'pending','sent','failed','cancelled'" in sql
    # доставки ссылаются на receipts с каскадным удалением
    assert "REFERENCES frigate_event_receipts(event_id) ON DELETE CASCADE" in sql


def test_load_migrations_includes_delivery_status_default() -> None:
    migrations = load_migrations()
    assert "0003_delivery_status_default" in migrations
    sql = migrations["0003_delivery_status_default"]
    # восстановления дефолта статуса доставок после 0002
    assert "ALTER TABLE frigate_notification_deliveries" in sql
    assert "ALTER COLUMN status SET DEFAULT 'pending'" in sql


def test_load_migrations_includes_notification_episodes() -> None:
    migrations = load_migrations()
    assert "0004_notification_episodes" in migrations
    sql = migrations["0004_notification_episodes"]
    assert "CREATE TABLE IF NOT EXISTS frigate_event_episodes" in sql
    assert "CREATE TABLE IF NOT EXISTS frigate_media_deliveries" in sql
    # эпизоды: статусы и причины закрытия
    assert "'event_ended','max_duration','watch_disabled'" in sql
    # доставки: типы медиа и статусы
    assert "'photo','video'" in sql
    assert "'pending','sent','failed','cancelled'" in sql
    # доставки ссылаются на эпизоды с каскадным удалением
    assert "REFERENCES frigate_event_episodes(episode_id) ON DELETE CASCADE" in sql
    # queued-receipt больше не блокирует обработку: старые записи чистятся,
    # event-level доставки из 0002 удаляются
    assert "DELETE FROM frigate_event_receipts WHERE decision = 'queued'" in sql
    assert "DROP TABLE IF EXISTS frigate_notification_deliveries" in sql


def test_load_migrations_includes_episode_safety() -> None:
    migrations = load_migrations()
    assert "0005_episode_safety" in migrations
    sql = migrations["0005_episode_safety"]
    # нормализация закрытых эпизодов без ended_at
    assert "UPDATE frigate_event_episodes" in sql
    assert "COALESCE(ended_at, started_at)" in sql
    # CHECK end_reason расширяется false_positive (пересоздание констрейнта)
    assert "DROP CONSTRAINT IF EXISTS frigate_event_episodes_end_reason_check" in sql
    assert "'event_ended','max_duration','watch_disabled','false_positive'" in sql


def test_load_migrations_includes_camera_scenarios() -> None:
    migrations = load_migrations()
    assert "0006_camera_scenarios" in migrations
    sql = migrations["0006_camera_scenarios"]
    assert "CREATE TABLE IF NOT EXISTS camera_scenarios" in sql
    assert "CREATE TABLE IF NOT EXISTS camera_scenario_incidents" in sql
    assert "CREATE TABLE IF NOT EXISTS camera_scenario_deliveries" in sql
    # статусы инцидентов и доставок, unique/каскады
    assert "'dwelling','vision_pending','confirmed','rejected','unknown'" in sql
    assert "'suppressed','expired','cancelled'" in sql
    assert "'pending','sent','failed','cancelled'" in sql
    assert "has_snapshot boolean NOT NULL DEFAULT true" in sql
    assert "UNIQUE (scenario_id, event_id)" in sql
    assert "REFERENCES camera_scenarios(id) ON DELETE CASCADE" in sql
    assert "REFERENCES camera_scenario_incidents(id) ON DELETE CASCADE" in sql
    assert "PRIMARY KEY (incident_id, channel, chat_id)" in sql
    # индексы выборок due/активных
    assert "ON camera_scenario_incidents (status, last_seen_at)" in sql
    assert "ON camera_scenario_incidents (scenario_id, status)" in sql
    assert "ON camera_scenario_deliveries (status, next_attempt_at)" in sql


def test_load_migrations_includes_debug_logs() -> None:
    migrations = load_migrations()
    assert "0007_debug_logs" in migrations
    sql = migrations["0007_debug_logs"]
    assert "CREATE TABLE IF NOT EXISTS debug_logs" in sql
    assert "GENERATED ALWAYS AS IDENTITY PRIMARY KEY" in sql
    assert "level IN ('info','warning','error')" in sql
    assert "char_length(source) BETWEEN 1 AND 64" in sql
    assert "char_length(message) BETWEEN 1 AND 1000" in sql
    assert "jsonb_typeof(details) = 'object'" in sql
    assert "ON debug_logs (created_at)" in sql
    assert "ON debug_logs (source, id DESC)" in sql
    assert "ON debug_logs (level, id DESC)" in sql


def test_load_migrations_includes_voice_delivery_channels() -> None:
    migrations = load_migrations()
    assert "0008_voice_delivery_channels" in migrations
    sql = migrations["0008_voice_delivery_channels"]
    # Новые каналы сценария: telegram/voice, backfill notify/counter.
    assert "ADD COLUMN IF NOT EXISTS delivery_channels text[] NOT NULL DEFAULT '{telegram}'" in sql
    assert "WHEN action = 'counter' THEN '{}'::text[]" in sql
    assert "ELSE '{telegram}'::text[]" in sql
    assert "delivery_channels <@ ARRAY['telegram','voice']::text[]" in sql
    assert "cardinality(delivery_channels) BETWEEN 1 AND 2" in sql
    assert "cardinality(delivery_channels) = 0" in sql
    # delivery_channels не должен менять существующий CHECK action.
    assert "DROP CONSTRAINT IF EXISTS camera_scenarios_action_check" not in sql
    # Доставки: новый id-PK, nullable chat_id, voice-канал, unique с NULLS NOT DISTINCT.
    assert "ADD COLUMN IF NOT EXISTS id uuid NOT NULL DEFAULT gen_random_uuid()" in sql
    assert "DROP CONSTRAINT IF EXISTS camera_scenario_deliveries_pkey" in sql
    assert "PRIMARY KEY (id)" in sql
    assert "ALTER COLUMN chat_id DROP NOT NULL" in sql
    assert "DROP CONSTRAINT IF EXISTS camera_scenario_deliveries_channel_check" in sql
    assert "CHECK (channel IN ('telegram','voice'))" in sql
    assert "UNIQUE NULLS NOT DISTINCT (incident_id, channel, chat_id)" in sql
    assert "channel = 'telegram' AND chat_id IS NOT NULL AND chat_id > 0" in sql
    assert "channel = 'voice' AND chat_id IS NULL" in sql
    assert "ON camera_scenario_deliveries (channel, status, next_attempt_at)" in sql


def test_load_migrations_includes_alice_connection_state() -> None:
    migrations = load_migrations()
    assert "0009_alice_connection_state" in migrations
    sql = migrations["0009_alice_connection_state"]
    assert "INSERT INTO app_states (key, value_type, value)" in sql
    assert "'alice_connected', 'boolean', 'false'::jsonb" in sql
    assert "ON CONFLICT (key) DO NOTHING" in sql


def test_load_migrations_includes_voice_messages() -> None:
    migrations = load_migrations()
    assert "0010_voice_messages" in migrations
    sql = migrations["0010_voice_messages"]
    assert "CREATE TABLE IF NOT EXISTS voice_messages" in sql
    assert "gen_random_uuid()" in sql
    assert "char_length(source) BETWEEN 1 AND 32" in sql
    assert "char_length(text) BETWEEN 1 AND 5000" in sql
    assert "status IN ('pending','sent','failed','cancelled')" in sql
    assert "DEFAULT 'pending'" in sql
    assert "attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0)" in sql
    assert "last_error text CHECK (last_error IS NULL OR char_length(last_error) <= 500)" in sql
    assert "created_at timestamptz NOT NULL DEFAULT now()" in sql
    assert "sent_at timestamptz" in sql
    assert "ON voice_messages (status, next_attempt_at, created_at, id)" in sql
    assert "ON voice_messages (created_at)" in sql


def test_load_migrations_includes_conversation_messages() -> None:
    migrations = load_migrations()
    assert "0011_conversation_messages" in migrations
    sql = migrations["0011_conversation_messages"]
    assert "CREATE TABLE IF NOT EXISTS conversation_messages" in sql
    assert "GENERATED ALWAYS AS IDENTITY PRIMARY KEY" in sql
    assert "char_length(conversation_key) BETWEEN 1 AND 64" in sql
    assert "role IN ('user','assistant')" in sql
    assert "char_length(content) BETWEEN 1 AND 20000" in sql
    assert "created_at timestamptz NOT NULL DEFAULT now()" in sql
    assert "ON conversation_messages (conversation_key, id DESC)" in sql
    assert "ON conversation_messages (created_at)" in sql


def test_load_migrations_includes_notification_events() -> None:
    migrations = load_migrations()
    assert "0012_notification_events" in migrations
    sql = migrations["0012_notification_events"]
    assert "CREATE TABLE IF NOT EXISTS notification_events" in sql
    assert "GENERATED ALWAYS AS IDENTITY PRIMARY KEY" in sql
    assert "dedup_key text NOT NULL UNIQUE CHECK (char_length(dedup_key) BETWEEN 1 AND 256)" in sql
    assert "source IN ('scenario','chat_voice','frigate')" in sql
    assert "channel IN ('telegram','voice')" in sql
    assert "char_length(text) BETWEEN 1 AND 5000" in sql
    assert "media_kind IS NULL OR media_kind IN ('photo','video')" in sql
    assert "occurred_at timestamptz NOT NULL" in sql
    assert "delivered_at timestamptz NOT NULL" in sql
    assert "ON notification_events (delivered_at DESC, id DESC)" in sql


def test_plan_applies_package_migrations_in_order() -> None:
    migrations = load_migrations()
    plan = plan_migrations(migrations, {})
    assert [migration.version for migration in plan] == [
        "0001_app_states",
        "0002_frigate_notifications",
        "0003_delivery_status_default",
        "0004_notification_episodes",
        "0005_episode_safety",
        "0006_camera_scenarios",
        "0007_debug_logs",
        "0008_voice_delivery_channels",
        "0009_alice_connection_state",
        "0010_voice_messages",
        "0011_conversation_messages",
        "0012_notification_events",
        "0013_voice_command_runs",
        "0014_eggs",
    ]
    assert all(migration.checksum == migration_checksum(migration.sql) for migration in plan)


def test_load_migrations_includes_voice_command_runs() -> None:
    migrations = load_migrations()
    assert "0013_voice_command_runs" in migrations
    sql = migrations["0013_voice_command_runs"]
    assert "CREATE TABLE IF NOT EXISTS voice_command_runs" in sql
    assert "id uuid PRIMARY KEY" in sql
    assert "source IN ('synthetic','file','microphone')" in sql
    assert "status IN ('ok','no_wake','no_speech','empty_transcript','error')" in sql
    assert "char_length(wake_model) BETWEEN 1 AND 128" in sql
    assert "char_length(stt_model) BETWEEN 1 AND 128" in sql
    assert "voice_message_id uuid" in sql
    assert "char_length(error) <= 500" in sql
    assert "jsonb_typeof(latency_ms) = 'object'" in sql
    assert "ON voice_command_runs (created_at)" in sql


def test_load_migrations_includes_eggs() -> None:
    migrations = load_migrations()
    assert "0014_eggs" in migrations
    sql = migrations["0014_eggs"]
    for table in (
        "coop_visits",
        "coop_egg_counts",
        "coop_egg_state",
        "coop_lay_events",
        "coop_collections",
        "coop_daily_stats",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    assert "frigate_event_id text NOT NULL UNIQUE" in sql
    assert "ended_at timestamptz NOT NULL CHECK (ended_at >= started_at)" in sql
    assert "status IN ('accepted','pending','rejected','ignored')" in sql
    assert "outcome IN ('lay','collection','unchanged','unknown')" in sql
    assert "jsonb_typeof(raw) = 'object'" in sql
    assert "status text NOT NULL DEFAULT 'ignored'" in sql
    assert "outcome text NOT NULL DEFAULT 'unknown'" in sql
    assert "id smallint PRIMARY KEY CHECK (id = 1)" in sql
    assert "pending_count_id uuid REFERENCES coop_egg_counts(id) ON DELETE SET NULL" in sql
    assert "INSERT INTO coop_egg_state (id, day) VALUES (1, CURRENT_DATE)" in sql
    assert "ON CONFLICT (id) DO NOTHING" in sql
    assert "ON DELETE CASCADE" in sql
    assert "method IN ('manual','auto')" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS coop_single_pending_count_idx" in sql
    assert "ON coop_egg_counts ((status)) WHERE status = 'pending'" in sql
    assert "coop_egg_counts (counted_at)" in sql
    assert "coop_lay_events (laid_at)" in sql
    assert "coop_visits (ended_at)" in sql
    assert "coop_collections (collected_at)" in sql
    assert "photo_file ~" in sql
    assert "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}" in sql
    assert "photo_attempts integer NOT NULL DEFAULT 0 CHECK (photo_attempts >= 0)" in sql
    assert "photo_next_attempt_at timestamptz" in sql
    assert "completed_at timestamptz" in sql
    assert "night_attempts integer NOT NULL DEFAULT 0 CHECK (night_attempts >= 0)" in sql
    assert "night_attempt_day date" in sql


def test_load_migrations_empty_dir(tmp_path) -> None:
    assert load_migrations(tmp_path) == {}


def test_first_migration_checksum_stable() -> None:
    # sha256 текста 0001_app_states.sql зафиксирован литералом: любое изменение
    # файла после применения миграции на сервере приведёт к несовпадению
    # checksum с записью в schema_migrations и ошибке мигратора.
    migrations = load_migrations()
    assert (
        migration_checksum(migrations["0001_app_states"])
        == "6e57c56ff40444992ff30cf61442a075adf4bf58ad6a219d6e9c7eca1e1c29b6"
    )
