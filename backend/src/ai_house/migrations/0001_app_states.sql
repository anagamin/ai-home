CREATE TABLE IF NOT EXISTS app_states (
    key text PRIMARY KEY,
    value_type text NOT NULL CHECK (value_type IN ('boolean')),
    value jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (jsonb_typeof(value) = value_type)
);
INSERT INTO app_states (key, value_type, value) VALUES ('watch_home', 'boolean', 'false'::jsonb)
ON CONFLICT (key) DO NOTHING;
