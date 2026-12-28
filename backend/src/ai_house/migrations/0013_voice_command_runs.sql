-- Учёт запусков голосовых команд (speech-worker, speech_benchmark).
-- Аудио в БД не хранится: только метаданные, транскрипт, ответ и latency по этапам.
-- Retention 30 дней (SPEECH_RETENTION_DAYS) — очистка воркером по created_at.

CREATE TABLE IF NOT EXISTS voice_command_runs (
    id uuid PRIMARY KEY,
    source text NOT NULL CHECK (source IN ('synthetic','file','microphone')),
    status text NOT NULL CHECK (status IN ('ok','no_wake','no_speech','empty_transcript','error')),
    wake_model text NOT NULL CHECK (char_length(wake_model) BETWEEN 1 AND 128),
    stt_model text NOT NULL CHECK (char_length(stt_model) BETWEEN 1 AND 128),
    transcript text CHECK (transcript IS NULL OR char_length(transcript) <= 20000),
    reply text CHECK (reply IS NULL OR char_length(reply) <= 20000),
    answer_status text CHECK (answer_status IS NULL OR answer_status IN ('ok','partial','error')),
    voice_message_id uuid,
    error text CHECK (error IS NULL OR char_length(error) <= 500),
    wake_score double precision CHECK (wake_score IS NULL OR (wake_score >= 0 AND wake_score <= 1)),
    audio_duration_seconds double precision CHECK (
        audio_duration_seconds IS NULL OR audio_duration_seconds >= 0
    ),
    command_duration_seconds double precision CHECK (
        command_duration_seconds IS NULL OR command_duration_seconds >= 0
    ),
    latency_ms jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(latency_ms) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS voice_command_runs_created_at_idx ON voice_command_runs (created_at);
