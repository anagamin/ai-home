# Хранение и ротация данных

Политика хранения и фактически действующие механизмы очистки. Фактическое состояние сервера — в [current-state.md](current-state.md); история изменений — в [deploy-log.md](deploy-log.md).

## Фактическая реализация

- **Frigate**: снапшоты включены (`retain.default: 7`, `quality: 90`); запись включена (`record.enabled: true`) для видео-уведомлений: detect-потоки (HEVC, `-c copy`), сегменты только вокруг событий, retention alerts/detections 10 дней. Пороги диска (раздел 3) не автоматизированы.
- **Docker-логи**: `logging: driver: json-file` с `max-size`/`max-file` для каждого сервиса (см. `infra/compose.yaml`); сроки — в таблице ниже (обычные 14 дней / 2 ГБ, отладочные 3 дня / 1 ГБ).
- **PostgreSQL** (миграции 0001–0014):
  - уведомления Frigate (`frigate_event_receipts`, `frigate_event_episodes`, `frigate_media_deliveries`, `frigate_notification_cursor`) — 30 дней (`FRIGATE_NOTIFY_RETENTION_DAYS`);
  - сценарии камер (`camera_scenarios`, `camera_scenario_incidents`, `camera_scenario_deliveries`) — 30 дней (`VISION_SCENARIOS_RETENTION_DAYS`), очистка раз в час в `vision-scenarios`;
  - `debug_logs` — 30 дней (`DEBUG_LOG_RETENTION_DAYS`), очистка `webchat` при старте и раз в час;
  - `conversation_messages` (ключ `main`, контекст — последние 12 сообщений за 24 ч, сбой → `partial`) — 30 дней (`CONVERSATION_RETENTION_DAYS`), `webchat`;
  - `voice_messages` (текст до `VOICE_CHAT_MAX_TEXT_LENGTH` = 1000; сценарии — `VOICE_TTS_MAX_TEXT_LENGTH` = 500) — только терминальные `sent/failed/cancelled` старше 30 дней (`VOICE_MESSAGE_RETENTION_DAYS`), `voice-notifier` при старте и раз в час (повтор при сбое не чаще раза в 60 с); `pending` разбирает воркер;
  - `notification_events` (одна запись на логическое уведомление, дедуп по `dedup_key`, запись при переходе в `sent`, без backfill) — 30 дней (`NOTIFICATION_EVENTS_RETENTION_DAYS`), `webchat` по `delivered_at`;
  - `voice_command_runs` и `*.wav.done`/`*.wav.failed` в inbox — 30 дней (`SPEECH_RETENTION_DAYS`), `speech-worker` при старте и раз в час; аудио в БД не хранится, необработанные `*.wav` не удаляются;
  - `coop_*` и фото `visit_/count_<uuid>.jpg` в `/srv/ai-house/data/eggs` — 30 дней (`EGG_RETENTION_DAYS`), очистка `egg-tracker` раз в сутки (файлы без ссылок в БД); `coop_daily_stats` — бессрочно.
- Остальные таблицы политики из раздела 1 (`conversations`, `messages`, `heatmap_cells`, `audit_log` и т.п.) — целевые, не созданы.

## 1. Политика хранения

| Категория | Срок / лимит | Где |
|---|---|---|
| Временные снимки (периодические сэмплы камер) | 24 ч | `media/` (файловое хранилище) |
| Снимки событий | 30 дней | `media/` |
| Видеофрагменты событий | 14 дней | `media/` |
| Обычные логи | 14 дней / лимит 2 ГБ | Docker-логи + `logs/` |
| Отладочные логи (сырые, файлы/stdout) | 3 дня / лимит 1 ГБ | `logs/` |
| Диагностический журнал `debug_logs` | 30 дней (`DEBUG_LOG_RETENTION_DAYS`, 1..365); очистка при старте и раз в час; отдельно от сырых отладочных логов | PostgreSQL (миграция 0007) |
| История диалогов | 30 дней (`CONVERSATION_RETENTION_DAYS`, 1..365) | PostgreSQL (`conversation_messages`, 0011; webchat и Telegram) |
| Очередь озвучки чата | 30 дней (`VOICE_MESSAGE_RETENTION_DAYS`, 1..365; только терминальные) | PostgreSQL (`voice_messages`, 0010) |
| Лента уведомлений | 30 дней (`NOTIFICATION_EVENTS_RETENTION_DAYS`, 1..365; `webchat`, по `delivered_at`) | PostgreSQL (`notification_events`, 0012) |
| `voice_command_runs` и обработанные файлы speech-worker | 30 дней (`SPEECH_RETENTION_DAYS`, 1..365; `speech-worker` при старте и раз в час; `*.wav` не удаляются) | PostgreSQL (0013) + `/srv/ai-house/data/speech-worker/inbox`; ADR-0014 |
| Учёт яиц (`coop_*`) и фото | 30 дней (`EGG_RETENTION_DAYS`, 1..365; `egg-tracker` раз в сутки); `coop_daily_stats` — бессрочно | PostgreSQL (0014) + `/srv/ai-house/data/eggs`; ADR-0016 |
| Тепловые карты | 1 год | PostgreSQL (`heatmap_cells`) |
| Аудит (`audit_log`, `tool_calls`) | 1 год | PostgreSQL |
| Метаданные медиа | пока жив соответствующий файл | PostgreSQL (`media_files`) |

Медиа — в файловом хранилище; в БД — только метаданные.

## 2. Агрегация в БД

| Уровень данных | Срок хранения |
|---|---|
| Исходные измерения (`sensor_measurements`) | ~90 дней |
| 5-минутные агрегаты | ~2 года |
| Почасовые (`sensor_hourly_stats`) и суточные (`sensor_daily_stats`) | бессрочно |

- Время — UTC; пользовательские запросы — в часовом поясе дома.
- Средние считаются с учётом времени и пропусков; **отсутствующие значения не считаются нулём** (`unknown`, а не `0`).
- Оценка объёма: 30 датчиков × 1 измерение/мин × 10 лет ≈ 157,68 млн измерений — приемлемо для PostgreSQL при агрегатах и индексах.

## 3. Пороги заполнения диска

| Порог | Действие |
|---|---|
| **70%** | Предупреждение (уведомление владельцу) |
| **80%** | Усиленная очистка временных данных (временные снимки, отладочные логи) |
| **90%** | Остановка необязательной записи видео |
| **95%** | Остановка фоновых медиазадач + критическое уведомление |

## 4. Ориентиры объёмов (для планирования)

- Временные снимки, 5 камер: 1 снимок / 10 с × 200 КБ × 5 ≈ 8,64 ГБ/сутки ≈ 3,15 ТБ/год — поэтому хранятся только 24 ч; событийные снимки и видео по событиям зависят от частоты событий (сроки — в разделе 1).
- Постоянное видео, 5 камер: 5 × 2 Мбит/с ≈ 108 ГБ/сутки — нецелесообразно на 1,9 ТБ (≈ 17 дней без ротации), допустимо только с внешним накопителем.
- Измерения датчиков: 30 × 1/мин ≈ 43,2 тыс./сутки; с агрегатами несущественно для SSD.

## 5. Правила очистки

- **Удаление только в явно разрешённых каталогах/категориях** по утверждённой политике; никаких «rm по маске» за пределами разрешённых путей.
- Очистка не трогает: аудиты (до истечения срока), агрегаты, бэкапы, конфигурации, модели.
- Очистка логируется; перед очисткой на 80%+ — уведомление владельцу.
- При «unknown» состоянии файла/категории (например, нестандартное имя) — не удалять, а сообщить.
