-- Fix доставки уведомлений: у frigate_notification_deliveries.status не было
-- DEFAULT 'pending', а record_receipt() вставляет доставки как (event_id, chat_id),
-- рассчитывая на дефолт. Из-за этого первый receipt с decision='queued' падал
-- с NotNullViolation (выявлено в проде 26.12.2026 при живой проверке доставки).
-- 0002 не переписывается: checksum применённой миграции менять нельзя.

ALTER TABLE frigate_notification_deliveries ALTER COLUMN status SET DEFAULT 'pending';
