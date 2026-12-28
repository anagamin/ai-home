CREATE TABLE IF NOT EXISTS notification_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dedup_key text NOT NULL UNIQUE CHECK (char_length(dedup_key) BETWEEN 1 AND 256),
    source text NOT NULL CHECK (source IN ('scenario','chat_voice','frigate')),
    channel text NOT NULL CHECK (channel IN ('telegram','voice')),
    text text NOT NULL CHECK (char_length(text) BETWEEN 1 AND 5000),
    camera text,
    zone text,
    label text,
    media_kind text CHECK (media_kind IS NULL OR media_kind IN ('photo','video')),
    occurred_at timestamptz NOT NULL,
    delivered_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS notification_events_recent_idx ON notification_events (delivered_at DESC, id DESC);
