-- Эпизоды уведомлений Frigate: длинное событие разбивается на эпизоды по
-- FRIGATE_NOTIFY_EVENT_MAX_SECONDS (фото в начале эпизода, видео в конце).
-- frigate_event_episodes — эпизоды событий (эпизод 0 = всё событие, если оно
-- уложилось в одну минуту; episode_id = "<event_id>:<episode_index>").
-- frigate_media_deliveries — доставка фото/видео эпизода одному chat_id.
-- frigate_notification_deliveries (event-level доставки из 0002) больше не
-- используются и удаляются; queued-receipts не блокируют обработку событий
-- (блокируют только терминальные: watch_disabled/stale/unsupported/false_positive).

CREATE TABLE IF NOT EXISTS frigate_event_episodes (
    episode_id text PRIMARY KEY,                -- "<event_id>:<episode_index>"
    event_id text NOT NULL,
    episode_index integer NOT NULL,
    camera text NOT NULL,
    label text NOT NULL,
    started_at double precision NOT NULL,       -- epoch seconds UTC
    ended_at double precision,
    status text NOT NULL CHECK (status IN ('open','closed')),
    end_reason text CHECK (end_reason IN ('event_ended','max_duration','watch_disabled')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (event_id, episode_index)
);
CREATE INDEX IF NOT EXISTS frigate_event_episodes_open_idx ON frigate_event_episodes (status, event_id);

CREATE TABLE IF NOT EXISTS frigate_media_deliveries (
    episode_id text NOT NULL REFERENCES frigate_event_episodes(episode_id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('photo','video')),
    chat_id bigint NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','failed','cancelled')),
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    sent_at timestamptz,
    PRIMARY KEY (episode_id, kind, chat_id)
);
CREATE INDEX IF NOT EXISTS frigate_media_deliveries_due_idx ON frigate_media_deliveries (status, next_attempt_at);

DELETE FROM frigate_event_receipts WHERE decision = 'queued';
DROP TABLE IF EXISTS frigate_notification_deliveries;
