# MQTT: соглашение о топиках

> Черновик соглашения; собственные топики `aihouse/` пока не публикуются. Брокер Mosquitto используется Frigate.

## Фактическое использование

- **Mosquitto 2.0.23** на сервере (порт 1883); пользователь `frigate` (ACL `readwrite frigate/#`), пароль — в `mosquitto/config/passwd`; риск смены — в [security.md](security.md).
- **Frigate публикует** топики `frigate/<camera>/<label>` (счётчики детекций).
- **webchat, telegram-bot, frigate-notifier, vision-scenarios, egg-tracker MQTT не используют** — работают через REST API Frigate и PostgreSQL; топики `aihouse/` ниже — целевая схема.

## 1. Соглашение об именовании

- Все собственные топики AI House — под префиксом **`aihouse/`**.
- Схема: `aihouse/<домен>/<объект>/<параметр>`: домен — `vision`, `workflows`, `system`, `sensors`, `notifications`; объект — камера/помещение/сценарий (`coop`, `pigsty`, `living_room`, `coop_evening`); имена — английские, `snake_case`.
- Топики Zigbee2MQTT/Home Assistant идут по своим соглашениям.

## 2. Примеры топиков

| Топик | Направление | Содержание |
|---|---|---|
| `aihouse/vision/coop/chicken_count` | публикация | Текущий подсчёт кур (событие) |
| `aihouse/workflows/coop_evening/status` | публикация | Статус закрытия курятника |
| `aihouse/system/health` | публикация | Здоровье компонентов AI House Core |
| `aihouse/commands/...` | команда | Командные сообщения (раздел 4) |

## 3. Envelope события

```json
{
  "event_id": "b1c2...uuid",
  "event_type": "vision.predator_detected",
  "schema_version": 1,
  "source": "vision-worker",
  "occurred_at": "2026-12-25T18:42:10Z",
  "correlation_id": "a3f4...uuid",
  "payload": {"camera_id": "coop_cam_1", "label": "fox", "confidence": 0.83, "snapshot_ref": "media/events/..."}
}
```

- `occurred_at` — UTC (ISO 8601); `correlation_id` — трассировка цепочки; `schema_version` — эволюция форматов.

## 4. Формат команды

```json
{
  "command_id": "c5d6...uuid",
  "command_type": "coop_door.close",
  "created_at": "2026-12-25T18:45:00Z",
  "expires_at": "2026-12-25T18:45:30Z",
  "idempotency_key": "coop_door_close_20261225_evening",
  "payload": {"entity_id": "cover.coop_door", "position": "closed"}
}
```

- **`expires_at` обязателен**: устаревшие команды не выполняются (срок — секунды/минуты).
- **Идемпотентность**: повторная доставка не даёт двойной эффект; дубликаты распознаются по `command_id`/`idempotency_key`; подписчик обрабатывает повторы.

## 5. Retained-правила

- **Не использовать retained** для опасных команд и одноразовых действий (после переподключения команда не должна «выстрелить» повторно).
- Retained допустим только для идемпотентных статусов последнего значения (например, `aihouse/system/health`).

## 6. Учётные записи и ACL

- **Отдельные учётные записи и ACL для каждого сервиса** (AI House Core, vision-worker, Zigbee2MQTT, Home Assistant и т.д.) — каждая видит только свои топики; общих записей и анонимного доступа нет.
- ACL фиксируется в конфигурации Mosquitto (`infra/` при реализации). **Видео через MQTT не передаётся** (только метаданные/события/ссылки); большие бинарные payload — антипаттерн, медиа идут через файловое хранилище.
