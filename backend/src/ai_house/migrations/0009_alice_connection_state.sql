-- Подключение к голосовой колонке «Алиса»: постоянное состояние в app_states.
-- Сид-строка false; ON CONFLICT DO NOTHING — идемпотентно.

INSERT INTO app_states (key, value_type, value)
VALUES ('alice_connected', 'boolean', 'false'::jsonb)
ON CONFLICT (key) DO NOTHING;
