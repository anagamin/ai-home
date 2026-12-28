-- Очередь озвучки чата (source='webchat').
-- Текст хранится уже нормализованным/обрезанным до VOICE_CHAT_MAX_TEXT_LENGTH (1000).
-- Сценарии идут через camera_scenario_deliveries (лимит VOICE_TTS_MAX_TEXT_LENGTH=500)
-- и в voice_messages не попадают.
-- Очистка старых терминальных записей (sent/failed/cancelled) — по
-- VOICE_MESSAGE_RETENTION_DAYS (по умолчанию 30 дней); pending удаляет воркер по max age/retry.

CREATE TABLE IF NOT EXISTS voice_messages (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source text NOT NULL CHECK (char_length(source) BETWEEN 1 AND 32),
    text text NOT NULL CHECK (char_length(text) BETWEEN 1 AND 5000),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','failed','cancelled')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error text CHECK (last_error IS NULL OR char_length(last_error) <= 500),
    created_at timestamptz NOT NULL DEFAULT now(),
    sent_at timestamptz
);
CREATE INDEX IF NOT EXISTS voice_messages_due_idx ON voice_messages (status, next_attempt_at, created_at, id);
CREATE INDEX IF NOT EXISTS voice_messages_created_at_idx ON voice_messages (created_at);
