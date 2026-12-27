-- Журнал отладки: значимые события и ошибки сервисов (вкладка «Отладка»).
-- Применяется поверх миграций 0001–0006; forward-only; очистка по retention
-- выполняется кодом (DEBUG_LOG_RETENTION_DAYS, по умолчанию 30 дней).

CREATE TABLE IF NOT EXISTS debug_logs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    level text NOT NULL CHECK (level IN ('info','warning','error')),
    source text NOT NULL CHECK (char_length(source) BETWEEN 1 AND 64),
    message text NOT NULL CHECK (char_length(message) BETWEEN 1 AND 1000),
    details jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(details) = 'object')
);
CREATE INDEX IF NOT EXISTS debug_logs_created_at_idx ON debug_logs (created_at);
CREATE INDEX IF NOT EXISTS debug_logs_source_id_idx ON debug_logs (source, id DESC);
CREATE INDEX IF NOT EXISTS debug_logs_level_id_idx ON debug_logs (level, id DESC);
