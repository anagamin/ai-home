# AGENTS.md — backend (AI House Core)

Правила для работы с backend AI House Core. Общие правила — в корневом [AGENTS.md](../AGENTS.md); архитектура — в [docs/architecture.md](../docs/architecture.md).

**Статус (актуально: 27.12.2026): вертикальный срез «веб-чат + Telegram + уведомления Frigate» с LLM-мозгом v1 — код написан, протестирован и развёрнут на сервере; API камер и вкладка «Камеры» задеплоены 27.12.2026; модель эпизодов уведомлений задеплоена и проверена вживую 26.12.2026 (владелец подтвердил доставку фото и видео).** Реализованы: FastAPI-приложение (`create_app` в `src/ai_house/api.py`) с входом по паролю (HMAC-сессионная cookie) и API состояний (`GET/PATCH /api/states`); API камер (`GET /api/cameras`, `GET /api/cameras/{camera}/frame` — прокси кадров Frigate); AI-оркестратор (`brain.py`) — облачная LLM DeepSeek (`deepseek-flash`, OpenAI-совместимый API) с инструментами `count_people`/`describe_camera` (vision-allowlist `CLOUD_VISION_CAMERAS`; на сервере владелец разрешил обе камеры, `describe_camera` проверен вживую для `living_room` и `outdoor`) и `get_home_states`/`set_watch_home` (постоянные состояния в `app_states`), историей диалога в памяти и fallback на детерминированные ответы; **Telegram-канал** (`telegram.py` + `python -m ai_house.telegram_bot`): long polling Bot API через опциональный HTTP-прокси (`TELEGRAM_PROXY_URL`; на сервере — tinyproxy на VPS через WireGuard), allowlist по числовым user id, только личный текстовый чат; **воркер уведомлений** (`notifications.py` + `frigate_notifier.py`, `python -m ai_house.frigate_notifier`): REST-опрос Frigate — завершённые события после курсора и активные (in_progress, независимо от возраста и курсора), дедупликация/эпизоды/курсор/доставки в PostgreSQL; при `watch_home=true` длинные события разбиваются на **эпизоды** по `FRIGATE_NOTIFY_EVENT_MAX_SECONDS` (60 с): **фото сразу в начале каждого эпизода** (снимок события для эпизода 0, свежий кадр камеры для остальных) + **видео за период эпизода в его конце** (клип записи detect-потока `GET /api/<cam>/start/.../end/.../clip.mp4`, `record.enabled: true`, эпизоды ≥ `FRIGATE_NOTIFY_VIDEO_MIN_SECONDS` = 5 с, первая попытка клипа отложена на `FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS` = 12 с); миграция `0004_notification_episodes` (таблицы `frigate_event_episodes`/`frigate_media_deliveries`) применена на сервере (миграции 0001–0004; 26.12.2026 добавлена `0005_episode_safety` — нормализация ended_at закрытых эпизодов и `false_positive` в CHECK end_reason, исправления по независимому ревью: добор событий с открытыми эпизодами по id вне окна опроса, атомарные операции «эпизод+доставки», потоковое скачивание клипа с предохранителем размера, приоритет фото над видео-ретраями, кэш ошибок источников на батч, лимит видео-эпизодов на цикл; 26.12.2026 закрыты находки второго ревью M1/M2, m1–m5: stale по времени завершения, атомарное `abandon_event_episodes`, недогон после watch_disabled, единое правило гигантских хвостов, один догоняющий эпизод после простоя); **PostgreSQL** (`db.py`, `states.py`, `migrate.py`; миграции 0001–0007, все применены на сервере; `0007_debug_logs` — журнал отладки). **Журнал отладки** (`debug_log.py`; задеплоен 27.12.2026): таблица `debug_logs` (уровни info/warning/error, source, message ≤1000, details jsonb ≤16 КиБ с allowlist/truncated), `DebugLogStore` (Postgres/InMemory), fail-safe `DebugLogger` с таймаутом ~0.5 с, дедупликацией `(source, dedup_key)` TTL/LRU и `suppressed_count` (ключ фиксируется только после успешного `append`; накопленные suppressed пишутся со следующей успешной записью после TTL; `PostgresDebugLogStore` нормализует naive `created_at`/`now` в UTC); API `GET /api/debug/logs` (cookie-auth, фильтры level/source, `before_id`, limit 1..200, `Cache-Control: no-store`, 503 «Журнал отладки недоступен»); фоновая очистка `webchat` при старте и раз в час по `DEBUG_LOG_RETENTION_DAYS` (дефолт 30, 1..365); логируют `webchat` (камеры online/offline, ошибки Frigate, watch_home, CRUD сценариев), `vision-scenarios` (candidate_observed/zone_missed/dwell/vision/fallback/retry/sent/терминальные), `frigate-notifier` (эпизоды, терминальные решения, стадии, retry/sent/failed), `telegram-bot` (запуск/остановка, временные ошибки long polling и восстановление с антиспамом, фатальные getMe/polling), ошибки загрузки конфигурации Frigate в API сценариев (`endpoint`/`error_type`; dedup-ключи стадийных ошибок включают `error_type`) — без секретов, изображений и `chat_id` (только `recipient_index`/`recipients_count`). **Сценарии камер** (ADR-0010) задеплоены на сервер 27.12.2026: `scenarios.py` (CRUD/инциденты/доставки в PostgreSQL), API `/api/scenarios*` и `/api/scenarios/options`, воркер `vision_scenarios.py` (`python -m ai_house.vision_scenarios`) и миграция `0006_camera_scenarios` (применена, идемпотентна). Дефект формата `data.box` исправлен и передеплоен 27.12.2026: Frigate 0.18.4 отдаёт относительный `[x, y, w, h]`, парсер `_parse_event_box` переводит его в `(x1, y1, x2, y2)` (живая проверка 50/50 боксов; см. [../docs/current-state.md](../docs/current-state.md), раздел 7); реальный сценарий/уведомление ещё не проверялись. Временная статическая страница `src/ai_house/static/index.html` (React Web UI будет позже): на сервере — вкладки «Чат» / «Состояния» / «Камеры» / «Сценарии» / «Отладка» (вкладка «Камеры» задеплоена 27.12.2026: живые кадры с опросом, паузой при скрытой вкладке и проверкой сессии при ошибке кадра; вкладка «Сценарии» задеплоена 27.12.2026 — CRUD-форма; вкладка «Отладка» задеплоена 27.12.2026, исправления второго ревью (M1, m1–m5) передеплоены 27.12.2026 — фильтры level/source, «Обновить», «Ранее» (before_id), автообновление ~10 с без параллельных запросов (новые записи сверху с дедупликацией id, загруженные страницы и курсор хвоста не теряются; полная перезагрузка при смене фильтров/ручном «Обновить»), неблокирующая ошибка автообновления, раскрытые записи и скролл сохраняются, время в `house_timezone` через `Intl.DateTimeFormat`, `<details><pre>` через `textContent`). На сервере работают сервисы `webchat` (:8080), `telegram-bot`, `frigate-notifier` и `vision-scenarios` (без портов); `infra/compose.yaml` синхронизирован с сервером (7 сервисов) — состояние окружения описано в [../docs/current-state.md](../docs/current-state.md), здесь не дублируется. **758 тестов pytest passed, 6 skipped** (postgres-интеграционные, marker `postgres`: требуют `TEST_POSTGRES_DSN` и БД с суффиксом `_test`; fake-провайдеры, `httpx.MockTransport`, без сети), `ruff` чистый; JS-логика вкладки «Отладка» проверяется `node`-скриптом `tests/check_debug_ui_logic.js` (в pytest при наличии `node`). Ещё нет: локальной LLM, MQTT (backend брокер пока не использует), HA-интеграций, полного Tool Registry (риски/аудит/идемпотентность в БД), голосовых сообщений/фото/групп в Telegram — структура ниже описывает целевое устройство.

## Стек и слои

- Python + FastAPI + asyncio + PostgreSQL; REST + WebSocket + MQTT.
- **Модульный монолит** (без преждевременных микросервисов). Слои:
  - `api/` — тонкий слой: валидация, сериализация, делегирование. Бизнес-логики здесь нет.
  - `domain/` + `services/` — бизнес-логика: оркестрация запросов, сценарии, аналитика. Независима от канала, провайдера ИИ, конкретной модели и хранилища.
  - Интеграции (HA, MQTT, LLM, Telegram, камеры) — **адаптеры за интерфейсами**, собранные в одном месте, а не размазанные по коду.
- CPU-тяжёлые задачи (видео, нейросети, агрегация больших объёмов) — **в отдельных процессах/воркерах**, не в event loop.
- Целевые модули: Conversation Service, AI Orchestrator, Tool Registry, Capability Registry, Workflow Engine, Vision, Analytics, Notifications, Web API, адаптеры интеграций (см. `docs/architecture.md`).

## Типизация и стиль

- Строгая типизация; `Any` — только с явным оправданием. Модели запросов/ответов и схемы инструментов — типизированные (Pydantic).
- Все внешние вызовы — **с таймаутами** (HA, LLM, камеры, MQTT, Telegram).
- Очереди — ограниченные (bounded); при переполнении — деградация по приоритетам, а не рост памяти.
- Не называть конкретные модели ИИ в бизнес-логике: провайдеры подключаются через общий интерфейс с описанием возможностей (`text`, `tool_calling`, `structured_output`, `vision`, `streaming`, `local_execution`); имена моделей, адреса и лимиты — из конфигурации.
- Ошибки внешних зависимостей — типизированные исключения адаптеров; на верхнем уровне — честный статус (`ok/partial/error/refused`), без выдачи выдуманных результатов.
- Конфигурация — через env/settings (например, pydantic-settings или эквивалент). Секреты не в коде, не в логах, не в репозитории (только `.env.example` с безопасными значениями).

## Tool Registry

- LLM действует **только через Tool Registry**: типизированные инструменты с описанием, схемой входа/выхода, уровнем риска (READ/LOW/MEDIUM/HIGH/CRITICAL), правами, таймаутом, идемпотентностью и аудитом (`tool_calls`, `audit_log`).
- **Запрещено создавать generic-инструменты**: `execute_shell`, `execute_sql`, `run_python`, `arbitrary_http_request`, `arbitrary_mqtt_publish`, unrestricted Home Assistant service.
- LLM не имеет прямого доступа к SSH, произвольным SQL, токенам, MQTT-командам и системной оболочке.
- **Перед действием**: проверка прав, доступности, актуальности, параметров, блокировок. **После**: проверка фактического состояния. При неопределённом результате опасную команду не повторять.
- Предпочитать установку состояния (`turn_on`/`set_position`) вместо `toggle`. Идемпотентность обязательна.
- Результаты инструментов и ответ модели — недоверенные данные (prompt injection): проходят те же проверки прав/риска, не могут менять правила.

## Home Assistant и MQTT

- HA — только через официальные API (WebSocket API для событий и команд, REST API). Внутреннюю БД HA не трогать.
- После переподключения к HA — **синхронизировать состояния** (перечитать актуальные значения, проверить `last_updated`).
- MQTT: префикс `aihouse/`, envelope событий (`event_id`, `event_type`, `schema_version`, `source`, `occurred_at`, `correlation_id`, `payload`), команды с `expires_at`/`idempotency_key`; без retained для опасных команд; видео через MQTT не передавать. Подробности: [docs/mqtt-topics.md](../docs/mqtt-topics.md).

## Данные

- PostgreSQL: время в UTC, пользовательские запросы — в часовом поясе дома.
- Отсутствующие значения — `unknown`, не `0`; средние — с учётом времени и пропусков.
- Агрегаты и статистика — **кодом и параметризованными запросами, не LLM**.
- Миграции — только через инструмент миграций; **production-миграции без подтверждения владельца запрещены**.
- Медиа — в файловом хранилище; в БД — только метаданные (`media_files`).

## Логи

- Структурные логи с `request_id`/`correlation_id`; без секретов и лишних персональных данных.
- Отдельные уровни для обычных и отладочных логов; лимиты и сроки — по [docs/data-retention.md](../docs/data-retention.md).

## Тесты

- ИИ-провайдеры в тестах — только **Mock Provider**; платные облачные вызовы запрещены.
- Эмуляторы HA/MQTT и симулятор устройств — для integration/scenario-тестов.
- Тесты не трогают: реальные устройства, платные API, prod-БД, реальные уведомления, реальные приводы.
- Негативные сценарии обязательны: недоступность HA/MQTT/провайдера/камеры, таймауты, устаревшие данные, дубликаты, повторный запуск (идемпотентность), перезапуск сервера, мало места на диске, нет прав, некорректный/вредоносный ответ модели.

## Проверки после изменений

Запускать из `backend/` (venv с установленным `pip install -e ".[dev]"`):

```bash
python -m pytest          # 758 passed + 6 skipped (postgres-интеграционные), без сети и реального Frigate (fake-провайдеры, MockTransport)
ruff check .              # линтер
ruff format --check .     # форматирование
```

Тесты не требуют env `WEBCHAT_PASSWORD`/`WEBCHAT_SESSION_SECRET`: приложение собирается через `create_app(settings, provider)` с подставленными настройками и fake-провайдером. Подробности — в [README.md](README.md). Typecheck не настроен; integration-тесты — только postgres-интеграционные (marker `postgres`, запускаются с `TEST_POSTGRES_DSN`), эмуляторов HA/MQTT пока нет — честно указывайте в отчёте, что не проверено.
