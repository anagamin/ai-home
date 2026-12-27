-- Голосовые уведомления: каналы доставки сценария (telegram/voice) и доставки
-- по нескольким каналам (id, nullable chat_id для voice).
-- Применяется поверх миграций 0001–0007; forward-only; идемпотентна в рамках
-- migrate.py; ручной повторный запуск перезапишет delivery_channels значениями
-- backfill по action (telegram/counter).

ALTER TABLE camera_scenarios
    ADD COLUMN IF NOT EXISTS delivery_channels text[] NOT NULL DEFAULT '{telegram}';

-- Backfill существующих сценариев: notify → {telegram}, counter → {}.
UPDATE camera_scenarios
SET delivery_channels = CASE
    WHEN action = 'counter' THEN '{}'::text[]
    ELSE '{telegram}'::text[]
END;

-- Допустимые каналы: только telegram/voice.
ALTER TABLE camera_scenarios
    DROP CONSTRAINT IF EXISTS camera_scenarios_delivery_channels_valid_check;
ALTER TABLE camera_scenarios
    ADD CONSTRAINT camera_scenarios_delivery_channels_valid_check
    CHECK (delivery_channels <@ ARRAY['telegram','voice']::text[]);

-- Для notify — 1..2 канала, для counter — ни одного (actions в API не смешиваются с action).
ALTER TABLE camera_scenarios
    DROP CONSTRAINT IF EXISTS camera_scenarios_delivery_channels_action_check;
ALTER TABLE camera_scenarios
    ADD CONSTRAINT camera_scenarios_delivery_channels_action_check
    CHECK (
        (action = 'notify' AND cardinality(delivery_channels) BETWEEN 1 AND 2)
        OR (action = 'counter' AND cardinality(delivery_channels) = 0)
    );

ALTER TABLE camera_scenario_deliveries
    ADD COLUMN IF NOT EXISTS id uuid NOT NULL DEFAULT gen_random_uuid();

-- Старый PK (incident_id, channel, chat_id) → PK (id).
ALTER TABLE camera_scenario_deliveries
    DROP CONSTRAINT IF EXISTS camera_scenario_deliveries_pkey;
ALTER TABLE camera_scenario_deliveries
    ADD CONSTRAINT camera_scenario_deliveries_pkey PRIMARY KEY (id);

-- Для voice chat_id отсутствует (NULL).
ALTER TABLE camera_scenario_deliveries
    ALTER COLUMN chat_id DROP NOT NULL;

ALTER TABLE camera_scenario_deliveries
    DROP CONSTRAINT IF EXISTS camera_scenario_deliveries_channel_check;
ALTER TABLE camera_scenario_deliveries
    ADD CONSTRAINT camera_scenario_deliveries_channel_check
    CHECK (channel IN ('telegram','voice'));

-- Одна voice-доставка (chat_id NULL) на инцидент и одна telegram-доставка на чат.
ALTER TABLE camera_scenario_deliveries
    DROP CONSTRAINT IF EXISTS camera_scenario_deliveries_incident_channel_chat_key;
ALTER TABLE camera_scenario_deliveries
    ADD CONSTRAINT camera_scenario_deliveries_incident_channel_chat_key
    UNIQUE NULLS NOT DISTINCT (incident_id, channel, chat_id);

-- Согласованность канала и chat_id: telegram — положительный chat_id, voice — NULL.
ALTER TABLE camera_scenario_deliveries
    DROP CONSTRAINT IF EXISTS camera_scenario_deliveries_channel_chat_check;
ALTER TABLE camera_scenario_deliveries
    ADD CONSTRAINT camera_scenario_deliveries_channel_chat_check
    CHECK (
        (channel = 'telegram' AND chat_id IS NOT NULL AND chat_id > 0)
        OR (channel = 'voice' AND chat_id IS NULL)
    );

CREATE INDEX IF NOT EXISTS camera_scenario_deliveries_channel_due_idx
    ON camera_scenario_deliveries (channel, status, next_attempt_at);
