-- История диалогов: общая история webchat и Telegram (ключ main) в PostgreSQL.
-- Контекст LLM — последние 12 сообщений за 24 часа; хранение — по retention
-- (CONVERSATION_RETENTION_DAYS, по умолчанию 30 дней, очистка кодом).

CREATE TABLE IF NOT EXISTS conversation_messages (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conversation_key text NOT NULL CHECK (char_length(conversation_key) BETWEEN 1 AND 64),
    role text NOT NULL CHECK (role IN ('user','assistant')),
    content text NOT NULL CHECK (char_length(content) BETWEEN 1 AND 20000),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS conversation_messages_key_id_idx ON conversation_messages (conversation_key, id DESC);
CREATE INDEX IF NOT EXISTS conversation_messages_created_at_idx ON conversation_messages (created_at);
