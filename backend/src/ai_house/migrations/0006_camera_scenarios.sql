-- Сценарии камер: условия (камера/зона/метки + dwell), инциденты и доставки.
-- Применяется поверх миграций 0001–0005; forward-only.

CREATE TABLE IF NOT EXISTS camera_scenarios (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    camera text NOT NULL,
    zone text NOT NULL,
    labels text[] NOT NULL CHECK (cardinality(labels) > 0),
    dwell_seconds double precision NOT NULL CHECK (dwell_seconds > 0),
    cooldown_seconds double precision NOT NULL CHECK (cooldown_seconds >= 0),
    action text NOT NULL CHECK (action IN ('notify','counter')),
    vision_prompt text,
    notification_template text,
    config_version integer NOT NULL DEFAULT 1,
    last_triggered_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS camera_scenario_incidents (
    id uuid PRIMARY KEY,
    scenario_id uuid NOT NULL REFERENCES camera_scenarios(id) ON DELETE CASCADE,
    scenario_version integer NOT NULL,
    event_id text NOT NULL,
    camera text NOT NULL,
    zone text NOT NULL,
    label text NOT NULL,
    first_seen_at timestamptz NOT NULL,
    last_seen_at timestamptz NOT NULL,
    dwell_reached_at timestamptz,
    status text NOT NULL CHECK (
        status IN (
            'dwelling','vision_pending','confirmed','rejected','unknown',
            'suppressed','expired','cancelled'
        )
    ),
    snapshot_box jsonb,
    has_snapshot boolean NOT NULL DEFAULT true,
    message_text text,
    vision_attempted_at timestamptz,
    vision_match boolean,
    vision_confidence double precision,
    vision_reason text,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (scenario_id, event_id)
);
CREATE INDEX IF NOT EXISTS camera_scenario_incidents_status_last_seen_idx
    ON camera_scenario_incidents (status, last_seen_at);
CREATE INDEX IF NOT EXISTS camera_scenario_incidents_scenario_status_idx
    ON camera_scenario_incidents (scenario_id, status);

CREATE TABLE IF NOT EXISTS camera_scenario_deliveries (
    incident_id uuid NOT NULL REFERENCES camera_scenario_incidents(id) ON DELETE CASCADE,
    channel text NOT NULL CHECK (channel = 'telegram'),
    chat_id bigint NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','failed','cancelled')),
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    sent_at timestamptz,
    PRIMARY KEY (incident_id, channel, chat_id)
);
CREATE INDEX IF NOT EXISTS camera_scenario_deliveries_due_idx
    ON camera_scenario_deliveries (status, next_attempt_at);
