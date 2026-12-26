-- Нормализация безопасности эпизодов (исправления по независимому ревью).
-- 1) Закрытые эпизоды без ended_at (закрывались watch_disabled до правки
--    close_all_open_episodes) получают ended_at = started_at: цепочка
--    «следующий эпизод стартует от конца предыдущего» не должна ломаться,
--    а доставка видео требует времени конца эпизода.
-- 2) CHECK end_reason расширяется значением 'false_positive': событие,
--    помеченное ложным срабатыванием после начала отслеживания, закрывает
--    свои эпизоды с этой причиной (видео/фото не отправляются).
-- Идемпотентно: UPDATE с COALESCE ничего не меняет при повторном прогоне,
-- constraint пересоздаётся через DROP IF EXISTS. Миграции forward-only:
-- откат кода на образ до 0004 без восстановления БД не поддерживается.

UPDATE frigate_event_episodes
SET ended_at = COALESCE(ended_at, started_at)
WHERE ended_at IS NULL;

ALTER TABLE frigate_event_episodes
    DROP CONSTRAINT IF EXISTS frigate_event_episodes_end_reason_check;
ALTER TABLE frigate_event_episodes
    ADD CONSTRAINT frigate_event_episodes_end_reason_check
    CHECK (end_reason IN ('event_ended','max_duration','watch_disabled','false_positive'));
