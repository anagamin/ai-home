-- Уведомления о детекциях Frigate: дедупликация событий, доставки и курсор опроса.
-- receipts: решение по каждому событию (одно на event_id, повторная обработка исключена).
-- deliveries: доставка одному chat_id (pending/sent/failed/cancelled) с попытками и backoff.
-- cursor: last_start_time (epoch seconds) — опрос /api/events идёт после этой отметки.

CREATE TABLE IF NOT EXISTS frigate_event_receipts (
    event_id text PRIMARY KEY,
    camera text NOT NULL,
    label text NOT NULL,
    start_time double precision NOT NULL,
    decision text NOT NULL CHECK (decision IN ('queued','watch_disabled','stale','unsupported','false_positive')),
    processed_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS frigate_event_receipts_processed_at_idx ON frigate_event_receipts (processed_at);

CREATE TABLE IF NOT EXISTS frigate_notification_deliveries (
    event_id text NOT NULL REFERENCES frigate_event_receipts(event_id) ON DELETE CASCADE,
    chat_id bigint NOT NULL,
    status text NOT NULL CHECK (status IN ('pending','sent','failed','cancelled')),
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    sent_at timestamptz,
    PRIMARY KEY (event_id, chat_id)
);
CREATE INDEX IF NOT EXISTS frigate_notification_deliveries_due_idx ON frigate_notification_deliveries (status, next_attempt_at);

CREATE TABLE IF NOT EXISTS frigate_notification_cursor (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    last_start_time double precision NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
