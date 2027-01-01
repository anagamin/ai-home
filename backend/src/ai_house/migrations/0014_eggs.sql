-- Учёт яиц в курятнике (egg-tracker, ADR-0016): визиты кур, подсчёты vision,
-- состояние гнезда, события кладки, ручные/авто-сборы и суточная статистика.
-- Фото хранятся на диске (EGG_PHOTO_DIR), в БД — только имена файлов
-- visit_<uuid>.jpg / count_<uuid>.jpg. Retention 30 дней для визитов,
-- подсчётов, кладок и сборов (coop_daily_stats — бессрочно).

CREATE TABLE IF NOT EXISTS coop_visits (
    id uuid PRIMARY KEY,
    frigate_event_id text NOT NULL UNIQUE CHECK (char_length(frigate_event_id) BETWEEN 1 AND 128),
    camera text NOT NULL CHECK (char_length(camera) BETWEEN 1 AND 64),
    started_at timestamptz NOT NULL,
    ended_at timestamptz NOT NULL CHECK (ended_at >= started_at),
    photo_file text CHECK (
        photo_file IS NULL
        OR (
            char_length(photo_file) <= 80
            AND photo_file ~ '^((visit|count)_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jpg)$'
        )
    ),
    photo_attempts integer NOT NULL DEFAULT 0 CHECK (photo_attempts >= 0),
    photo_next_attempt_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS coop_visits_started_at_idx ON coop_visits (started_at);
CREATE INDEX IF NOT EXISTS coop_visits_ended_at_idx ON coop_visits (ended_at);

CREATE TABLE IF NOT EXISTS coop_egg_counts (
    id uuid PRIMARY KEY,
    counted_at timestamptz NOT NULL DEFAULT now(),
    eggs integer CHECK (eggs IS NULL OR eggs >= 0),
    confidence double precision CHECK (
        confidence IS NULL OR (confidence >= 0 AND confidence <= 1)
    ),
    hen_present boolean,
    occluded boolean,
    reason text CHECK (reason IS NULL OR char_length(reason) <= 500),
    error text CHECK (error IS NULL OR char_length(error) <= 500),
    raw jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(raw) = 'object'),
    status text NOT NULL DEFAULT 'ignored' CHECK (
        status IN ('accepted','pending','rejected','ignored')
    ),
    outcome text NOT NULL DEFAULT 'unknown' CHECK (
        outcome IN ('lay','collection','unchanged','unknown')
    ),
    delta integer,
    current_before integer NOT NULL CHECK (current_before >= 0),
    photo_file text CHECK (
        photo_file IS NULL
        OR (
            char_length(photo_file) <= 80
            AND photo_file ~ '^((visit|count)_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jpg)$'
        )
    ),
    visit_id uuid REFERENCES coop_visits(id) ON DELETE SET NULL,
    verification_of uuid REFERENCES coop_egg_counts(id) ON DELETE SET NULL,
    completed_at timestamptz
);
CREATE INDEX IF NOT EXISTS coop_egg_counts_counted_at_idx ON coop_egg_counts (counted_at);
CREATE INDEX IF NOT EXISTS coop_egg_counts_visit_id_idx ON coop_egg_counts (visit_id);
CREATE INDEX IF NOT EXISTS coop_egg_counts_verification_of_idx
    ON coop_egg_counts (verification_of);
CREATE UNIQUE INDEX IF NOT EXISTS coop_single_pending_count_idx
    ON coop_egg_counts ((status)) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS coop_egg_state (
    id smallint PRIMARY KEY CHECK (id = 1),
    initialized boolean NOT NULL DEFAULT false,
    current_eggs integer NOT NULL DEFAULT 0 CHECK (current_eggs >= 0),
    laid_today integer NOT NULL DEFAULT 0 CHECK (laid_today >= 0),
    day date NOT NULL,
    dirty boolean NOT NULL DEFAULT true,
    pending_count_id uuid REFERENCES coop_egg_counts(id) ON DELETE SET NULL,
    last_count_at timestamptz,
    last_visit_end_at timestamptz,
    next_count_at timestamptz,
    night_recount_day date,
    night_attempts integer NOT NULL DEFAULT 0 CHECK (night_attempts >= 0),
    night_attempt_day date,
    event_cursor_start_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO coop_egg_state (id, day) VALUES (1, CURRENT_DATE) ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS coop_lay_events (
    id uuid PRIMARY KEY,
    laid_at timestamptz NOT NULL,
    visit_id uuid REFERENCES coop_visits(id) ON DELETE SET NULL,
    count_id uuid NOT NULL UNIQUE REFERENCES coop_egg_counts(id) ON DELETE CASCADE,
    photo_file text CHECK (
        photo_file IS NULL
        OR (
            char_length(photo_file) <= 80
            AND photo_file ~ '^((visit|count)_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jpg)$'
        )
    ),
    eggs_after integer CHECK (eggs_after IS NULL OR eggs_after >= 0),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS coop_lay_events_laid_at_idx ON coop_lay_events (laid_at);

CREATE TABLE IF NOT EXISTS coop_collections (
    id uuid PRIMARY KEY,
    collected_at timestamptz NOT NULL DEFAULT now(),
    method text NOT NULL CHECK (method IN ('manual','auto')),
    eggs_before integer CHECK (eggs_before IS NULL OR eggs_before >= 0),
    current_after integer CHECK (current_after IS NULL OR current_after >= 0),
    count_id uuid UNIQUE REFERENCES coop_egg_counts(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS coop_collections_collected_at_idx ON coop_collections (collected_at);

CREATE TABLE IF NOT EXISTS coop_daily_stats (
    day date PRIMARY KEY,
    laid_count integer NOT NULL DEFAULT 0 CHECK (laid_count >= 0),
    final_eggs integer CHECK (final_eggs IS NULL OR final_eggs >= 0),
    updated_at timestamptz NOT NULL DEFAULT now()
);
